"""The Overview's out-of-date device warning in the language of the page: the count while the page is locked, the device
names only after the setup code, and the sentence of an older Hub that sends no count."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from spoolwarden.setup_console import device_tab
from test_hub_page_audit import _serve, hub_app  # noqa: F401
from test_hub_presets_ui import AsHttps
from w2c01_lib import drive

ROOT = Path(__file__).resolve().parents[2]  # the repository, for the catalogues


@pytest.fixture
def hub(hub_app, lang, monkeypatch):  # noqa: F811
    monkeypatch.setenv('SPOOLWARDEN_STRINGS_DIR', str(Path(__file__).resolve().parents[2]/'strings'))
    app = AsHttps(hub_app[0])
    async def initial(scope, receive, send):
        if scope['type'] == 'http' and scope['path'].rstrip('/') == '/setup':
            scope = dict(scope, headers=[(k, v) for k, v in scope['headers'] if k != b'accept-language'] + [(b'accept-language', lang.encode())])
        return await app(scope, receive, send)
    running = _serve(initial, hub_app[1])
    try:
        yield running.url + '/setup'
    finally:
        running.stop()


# the page script: reads the warning locked, unlocked and locked again
DRIVE = """
location.hash="#overview";
await pageUp();
await until(()=>document.documentElement.lang===window.locale && SW.t("overview_checks_title")===window.title,"loaded locale");
const warning=()=>document.querySelector('.overview__checks [data-strip="devices.out-of-date"]')?.closest('.coll__item')?.querySelector('[data-col="title"] span');
const read=()=>warning()?.innerText;
if(!await maybe(read,120))return {failure:"no count",ledger:window.deviceLedger};
const snap=()=>({text:read(),fix:warning().closest('.coll__item').querySelector('[data-col="fix"] p')?.innerText,visible:!!warning().getClientRects().length,leaked:document.querySelector('.overview__checks').outerHTML.includes("BenchOld")});
const before=snap();
await unlockWithCode();
if(!await maybe(()=>read()?.includes("BenchOld"),120))return {failure:"no names",before,ledger:window.deviceLedger};
const named=snap();
chip().click();
const confirm=await until(()=>{const dlg=$("dialog[open]");return dlg && btnIn(dlg,T("lock_now"))},"lock now");
confirm.click();
await until(()=>SW.lock.state==="locked" && !!read() && !read().includes("BenchOld"),"count redraw");
const after=snap();
return {before,named,after,locale:document.documentElement.lang,title:SW.t("overview_checks_title"),ledger:window.deviceLedger};
"""


@pytest.mark.parametrize("lang,count,form", [("en", 1, "one"), ("en", 2, "other"), ("de", 1, "one"), ("de", 2, "other"), ("ru", 1, "one"), ("ru", 2, "few"), ("ru", 5, "many")])
def test_the_warning_is_said_in_the_pages_language(hub, tmp_path, monkeypatch, lang, count, form):
    names = [f"BenchOld{i}" for i in range(1, count+1)]
    pairs = [dict(id=f"p{i}", kind="phone", name=n, version="1.2.3") for i, n in enumerate(names)]
    pairs.extend([dict(id="current", name="BenchNew", kind="phone", version="2.0.0"), dict(id="unknown", name="BenchUnknown", kind="phone")])
    monkeypatch.setattr(device_tab, "_pairings", lambda: pairs)
    monkeypatch.setattr(device_tab, "_readers", lambda: [])
    monkeypatch.setattr(device_tab, "_phone_offer", lambda: "2.0.0")
    monkeypatch.setattr(device_tab, "_reader_offer", lambda: None)
    cat = json.loads((ROOT/'strings'/f'{lang}.json').read_text("utf-8"))
    init = f'localStorage.setItem("spoolwarden.language","{lang}");document.cookie="spoolwarden_lang={lang}; path=/";window.locale="{lang}";window.title={json.dumps(cat["overview_checks_title"])};'
    init += """
window.deviceLedger=[];
for(const method of ["GET","POST"]) window.__patch[method+" /setup/api/overview"]=j=>{
 window.deviceLedger.push({method,redacted:j.redacted,row:j.rows?.find(r=>r.key==="devices.out-of-date")});
 return j;
};
"""
    out = drive(hub, tmp_path, f"{lang}_{count}", DRIVE, init)
    assert "failure" not in out, out
    before, named, after = (out[k] for k in ("before", "named", "after"))
    assert all(x["visible"] for x in (before, named, after))
    assert not before["leaked"] and not after["leaked"] and named["leaked"]
    assert before["text"] == after["text"]
    assert all(named["text"].count(n) == 1 for n in names)
    assert not any(n in named["text"] for n in ("BenchNew", "BenchUnknown"))
    assert out["ledger"][0]["redacted"] and out["ledger"][-1]["redacted"]
    assert any(not item["redacted"] and item["row"]["device_names"] == names for item in out["ledger"])
    expected = [cat["check_devices_out_of_date"+suffix][form].format(count=count, names=", ".join(names)) for suffix in ("", "_named")]
    # Overview formats fix text as a sentence with hubText.
    raw = cat["check_devices_out_of_date_fix"].strip()
    fix = raw[0].upper() + raw[1:] + ("" if raw.endswith((".", "!", "?", "…")) else ".")
    assert all(x["fix"] == fix for x in (before, named, after))
    assert all(x["row"]["device_count"] == count for x in out["ledger"])
    assert all("device_names" not in x["row"] for x in out["ledger"] if x["redacted"])
    assert [before["text"], named["text"]] == expected


@pytest.mark.parametrize("lang", ["ru"])
def test_an_older_hubs_sentence_is_shown_as_it_came(hub, tmp_path, monkeypatch, lang):
    monkeypatch.setattr(device_tab, "rows", lambda: [{"kind":"phone", "out_of_date":True}])
    init = """
window.__patch["GET /setup/api/overview"] = j => {
 const row = j.rows.find(r=>r.key==="devices.out-of-date");
 delete row.device_count;
 row.text="Previous warning";
 row.fix="Previous advice";
 return j;
};
"""
    out = drive(hub, tmp_path, "older", """
location.hash="#overview";
await pageUp();
const row = await until(()=>document.querySelector('.overview__checks [data-strip="devices.out-of-date"]')?.closest('.coll__item'),"previous warning");
return {text:row.innerText};
""", init)
    assert "Previous warning" in out["text"] and "Previous advice" in out["text"]
