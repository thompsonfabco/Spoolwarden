"""Language packs: catalog (`strings/languages.xml`) and translation parity, Hub console routes under
`/setup/api/languages*`, `/setup/api/settings/language`, `/setup/api/strings/{name}`, kit API routes
`/api/languages` and `/api/strings/{name}`, and the Settings > General language UI in a real headless browser."""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from spoolwarden import config, languages, pairing
from test_hub_page_audit import SECTIONS, hub_app  # noqa: F401
from test_hub_presets_ui import _drive, hub  # noqa: F401
from test_hub_settings import PRELUDE
from test_setup_page import H, app, client, env, helper, manager, post  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
STRINGS_DIR = ROOT / "strings"
PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")


def _placeholders(text: str) -> set[str]:
    return set(PLACEHOLDER_RE.findall(text))


BUILD_NAMES = {"product", "command", "check_unit"}  # the marks the Hub fills before a pack reaches a page
PACK_CODES = [e["code"] for e in languages.catalog() if e["code"] != "en"]  # every language served as a pack


def _served_texts(code: str) -> dict:
    served = languages.strings_js(code).decode("utf-8")
    return json.loads(served[served.index(", {") + 2:served.rindex("));")])


def _forms(value) -> dict:
    return value if isinstance(value, dict) else {"": value}


@pytest.mark.parametrize("code", PACK_CODES)
def test_a_served_pack_has_the_names_filled_in_and_keeps_the_pages_fields(code: str, monkeypatch):
    monkeypatch.setattr(languages, "_read_state", lambda: (None, set()))
    source = json.loads(languages._safe_strings_file(f"{code}.json").read_text(encoding="utf-8"))
    served = _served_texts(code)
    assert set(served) == set(source)
    wrong = [key for key, value in source.items() for form, text in _forms(value).items()
             if _placeholders(_forms(served[key]).get(form, "")) != _placeholders(text) - BUILD_NAMES]
    assert not wrong, wrong[:5]


def test_a_plural_text_has_the_names_filled_in(tmp_path, monkeypatch):
    pack = tmp_path / "de.json"  # a pack with both marks inside plural forms
    pack.write_text(json.dumps({"app_name": "Spoolwarden", "command_name": "spoolwarden",
                                "many": {"one": "{product}: {count}", "other": "sudo {command} x {count}"}}), encoding="utf-8")
    monkeypatch.setattr(languages, "_read_state", lambda: (None, set()))
    monkeypatch.setattr(languages, "_safe_strings_file", lambda _name: pack)
    assert _served_texts("de")["many"] == {"one": "Spoolwarden: {count}", "other": "sudo spoolwarden x {count}"}


@pytest.mark.parametrize("code", ["de", "ru"])
def test_no_section_of_the_page_shows_a_raw_name_mark(code: str, hub, monkeypatch, tmp_path):
    monkeypatch.setattr(languages, "language_for", lambda _request: code)
    page = _drive(hub, tmp_path, """
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const busy = () => document.querySelector('main [aria-busy="true"]:not(button), main .skeleton__line');
async function settle() { await sleep(300); for (let i = 0; i < 100 && busy(); i++) await sleep(100); }
const marks = () => {
  const said = [document.body.innerText];
  for (const el of document.querySelectorAll("*")) for (const a of ["title", "aria-label", "placeholder"]) if (el.hasAttribute(a)) said.push(el.getAttribute(a));
  return said.flatMap((t) => t.match(/.{0,30}\\{(product|command)\\}.{0,30}/g) || []);
};
const out = { marks: {}, lengths: {} };
for (const name of __SECTIONS__) {
  location.hash = "#" + name;
  await settle();
  const found = marks();
  if (found.length) out.marks[name] = found.slice(0, 3);
  out.lengths[name] = (document.querySelector("main")?.innerText || "").length;
}
out.packed = Object.keys(window.SW_TEXT).length > 0 && window.SW_TEXT.flash_intro;
return out;
""".replace("__SECTIONS__", json.dumps(SECTIONS)))
    assert page["packed"] == _served_texts(code)["flash_intro"]  # the page did load this language
    assert all(page["lengths"].values()), page["lengths"]
    assert page["marks"] == {}


def test_languages_xml_catalog_and_translation_parity():
    xml_path = STRINGS_DIR / "languages.xml"
    assert xml_path.is_file(), f"missing {xml_path}"
    tree = ET.parse(xml_path)
    langs = {
        el.attrib["code"]: el.attrib
        for el in tree.getroot().findall(".//language")
        if "code" in el.attrib
    }
    assert {"en", "de", "ru"} <= set(langs)

    en = json.loads((STRINGS_DIR / "en.json").read_text(encoding="utf-8"))
    for code in ("de", "ru"):
        pack = STRINGS_DIR / f"{code}.json"
        if not pack.is_file():
            continue
        data = json.loads(pack.read_text(encoding="utf-8"))
        assert set(data) == set(en), f"{code}.json keys differ from en.json"
        for key, en_val in en.items():
            if isinstance(en_val, str) and isinstance(data[key], str):
                assert _placeholders(data[key]) == _placeholders(en_val), (
                    f"{code}.json placeholder mismatch for {key!r}: "
                    f"{_placeholders(data[key])} != {_placeholders(en_val)}"
                )


def test_the_languages_answer_says_which_language_the_next_page_gets(app):
    """`next` is the Hub's own rule for this browser: cookie, then every language asked for in order, then the Hub's setting."""
    c = client(app)
    assert post(c, "settings/language", {"hub": "de"}).json()["next"] == "de"
    asked = lambda header, cookie=None: c.get("/setup/api/languages", headers={"Accept-Language": header}, cookies={"spoolwarden_lang": cookie} if cookie else None).json()["next"]
    assert asked("pl,en;q=0.8") == "en"          # the second language asked for is English: not the Hub's German
    assert asked("pl") == "de" and asked("fr-FR,xx") == "de"          # nothing asked for is installed: the Hub's language
    assert asked("de-DE,en") == "de" and asked("pl,en", "de") == "de" and asked("de", "en") == "en"          # a stored choice wins
    assert asked("pl,en", "auto") == "en"          # "as the browser" is no stored choice


def test_setup_language_routes_and_strings_bundle(app):
    c = client(app)

    r = c.get("/setup/api/languages")
    assert r.status_code == 200
    status = r.json()
    assert status["hub"] == "en"
    assert isinstance(status["languages"], list) and isinstance(status["available"], list)

    r = post(c, "settings/language", {"hub": "de"})
    assert r.status_code == 200
    assert r.json()["hub"] == "de"

    r = post(c, "languages/de/remove", {})
    assert r.status_code == 409, r.text            # de is the active Hub language here
    assert "language_is_hub" in r.text
    r = post(c, "languages/ru/remove", {})
    assert r.status_code == 200, r.text            # ru is not the active one
    assert post(c, "languages/ru/install", {}).status_code == 200

    r = post(c, "languages/de/install", {})
    assert r.status_code == 200

    for code in ("de", "ru"):
        bundle = c.get(f"/setup/api/strings/{code}.js")
        assert bundle.status_code == 200
        assert "text/javascript" in bundle.headers["content-type"]
        assert bundle.headers.get("x-content-type-options") == "nosniff"
        assert bundle.text.strip()

    assert c.get("/setup/api/strings/zz.js").status_code == 404
    assert c.get("/setup/api/strings/de").status_code == 404

    # Reset Hub language back to English
    assert post(c, "settings/language", {"hub": "en"}).status_code == 200


def test_kit_language_routes(app, monkeypatch):
    c = client(app)
    cert_path = config.paths().etc / "cert.pem"
    if not cert_path.exists():
        cert_path.parent.mkdir(parents=True, exist_ok=True)
        cert_path.write_text("stub", encoding="utf-8")
    monkeypatch.setattr(pairing, "fingerprint", lambda _: "0" * 64)
    tok = pairing.redeem_code(pairing.issue().code)
    headers = {"Authorization": f"Bearer {tok}"}

    assert c.get("/api/languages").status_code == 401
    r = c.get("/api/languages", headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert "hub" in body and "languages" in body

    bundle = c.get("/api/strings/de.js", headers=headers)
    assert bundle.status_code == 200
    assert "text/javascript" in bundle.headers["content-type"]
    assert bundle.headers.get("x-content-type-options") == "nosniff"

    missing = c.get("/api/strings/zz.js", headers=headers)
    assert missing.status_code == 404


def test_settings_general_languages_dialog_and_select(hub, tmp_path):
    page = _drive(hub, tmp_path, PRELUDE + """
await loaded();
const more = await until(() => $('[data-action="language-more"]'), "Get more languages button");
more.click();
const dialog = await until(() => $(".settings__lang"), "languages dialog");
await until(() => $(".settings__lang-list") || $(".settings__lang p.muted"), "languages list");
const out = {
  dialogText: text(dialog),
  rows: [...dialog.querySelectorAll(".settings__lang-row")].map((r) => ({
    code: r.dataset.code,
    text: text(r),
  })),
  options: [...$('select[name="general.language"]').options].map((o) => ({
    value: o.value,
    label: o.textContent.trim(),
  })),
};
return out;
""")
    assert "Could not read the list of languages." not in page["dialogText"]
    by_code = {r["code"]: r["text"] for r in page["rows"]}
    assert "de" in by_code and "Deutsch" in by_code["de"]
    assert "ru" in by_code and "Русский" in by_code["ru"]

    opt_values = {o["value"] for o in page["options"]}
    assert "en" in opt_values
    assert "de" in opt_values
    assert "ru" in opt_values
