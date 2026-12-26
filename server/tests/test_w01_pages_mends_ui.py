"""What a person sees on the Hub page and the web app when a save is refused, a list cannot be read again, a setting has
no value or the database is down. The pages of test_hub_presets_ui and test_web_app_audit in a headless Chromium; the
page's own controls are pressed."""
import json

import pytest

from spoolwarden import events, reader_config, reader_tokens
from spoolwarden.setup_console import history_tab
from spoolwarden.inventory_client import InventoryError

from test_hub_page_audit import hub_app  # noqa: F401  fixture the hub fixture depends on
from test_hub_presets_ui import T, hub  # noqa: F401
from test_hub_webhook_form import COMMON as WEBHOOKS
from test_web_app_audit import served_web  # noqa: F401  (the fixture)
from test_w01_print_file_cleanup_ui import ARM as PRINT_FILES
from w2c01_lib import drive
from w3c01c_lib import drive_web

pytestmark = pytest.mark.browser_audit  # runs in the browser lane


# ----- B15
REFUSED_ARM = PRINT_FILES + r"""
window.days=30;
window.__fake["POST /setup/api/production/file-retention"]=()=>({status:400,json:{error:"the number was not kept"}});
const read=window.__fake["GET /setup/api/production/file-retention"];
window.__fake["GET /setup/api/production/file-retention"]=call=>call.url.includes("keep_days=")
 ?{status:503,json:{error:"no preview now"}}:read(call);
"""  # ARM: the clean-up page at 30 days, its save and its preview refused
REFUSED = r"""
await pageUp();
location.hash="#production?view=files";
const box=()=>document.querySelector("[data-print-files]");
await until(()=>box()?.querySelector("[name=keep_days]"),"page");
const press=value=>{typeInto(box().querySelector("[name=keep_days]"),value);box().querySelector('[data-action="print-files-save"]').click();};
press("60"); await maybe(()=>box().innerText.includes("The number was not kept."),30);
const save=box().innerText;
press("10"); await maybe(()=>box().innerText.includes("No preview now."),30);
box().scrollIntoView();
return {save,preview:box().innerText,dialog:!!$("dialog[open]")};
"""  # page script: a larger number (saved at once), then a smaller one (previewed first)


def test_a_refused_save_or_preview_of_the_print_files_is_shown(hub, tmp_path):  # noqa: F811
    out = drive(hub, tmp_path, "print_files_refused", REFUSED, REFUSED_ARM)
    assert "The number was not kept." in out["save"], out
    assert "No preview now." in out["preview"] and not out["dialog"], out


# ----- B16
FIFTY_MORE = r"""
await pageUp();
const real=await api("spools?offset=0&limit=50"), like=real.spools[0];
const all=Array.from({length:60},(_,i)=>({...like,id:i+1,state:"in_stock"}));
window.__fake["GET /setup/api/spools"]=c=>{const q=new URL(c.url,location.origin).searchParams;
  const o=Number(q.get("offset"))||0,n=Number(q.get("limit"))||50;
  return {json:{...real,spools:all.slice(o,o+n),total:60,offset:o,has_more:o+n<60}};};
window.__fake["GET /setup/api/spools/55"]=()=>({json:{authority:real.authority,spool:all[54]}});
location.hash="#spools/55";
const more=await until(()=>btnIn(document.body,T("spools_show_more")),"Show more");
const first=$(".spools-shown").textContent;
more.click();
await until(()=>$(".spools-shown").textContent!==first,"the next page");
$(".spools-shown").scrollIntoView();
return {shown:$(".spools-shown").textContent,want:T("spools_shown",{shown:60,total:60})};
"""  # page script: sixty spools, the page opened on the 55th, then Show more


def test_show_more_leaves_no_spool_out_on_a_page_opened_past_the_first_fifty(hub, tmp_path):  # noqa: F811
    out = drive(hub, tmp_path, "spools_past_fifty", FIFTY_MORE)
    assert out["shown"] == out["want"], out


# ----- N6
KEY_KEPT = WEBHOOKS + r"""
await unlockWithCode();
const hooks=panel({enabled:false});
document.body.append(hooks);
hooks.open=true;
await until(()=>btnIn(hooks,T("hook_save")),"the webhook form");
typeInto($("input",hooks),"https://example.org/new");
window.__fake["GET "+path]=()=>({status:500,json:{error:"List unavailable"}});
btnIn(hooks,T("hook_save")).click();
await until(()=>hooks.textContent.includes("List unavailable"),"the failed read");
const shown=hooks.textContent.includes("temporary-key");
btnIn(hooks,T("hook_save")).click();
await until(()=>calls("POST "+path).length===2,"the second save");
hooks.scrollIntoView();
return {shown,first:JSON.parse(calls("POST "+path)[0].body).url,second:JSON.parse(calls("POST "+path)[1].body).url};
"""  # page script: a new webhook saved, the list not read again, Save pressed once more


def test_a_new_webhooks_key_is_shown_when_the_list_cannot_be_read_again(hub, tmp_path):  # noqa: F811
    out = drive(hub, tmp_path, "webhook_key_kept", KEY_KEPT)
    assert out == {"shown": True, "first": "https://example.org/new", "second": ""}


# ----- N18
REPAIR = "Run sudo spoolwarden enterprise policy repair."  # a server's sentence with its repair command
SIGN_IN_DOWN = r"""
await pageUp();
const {entAuthErrorText}=await import("/setup/setup_enterprise_auth.js");
const say=(data)=>entAuthErrorText(Object.assign(new Error("x"),{data}));
const out={down:say({code:"ent_db_unavailable",message:"__REPAIR__"}),bare:say({code:"ent_db_unavailable"}),
  busy:say({code:"ent_db_unavailable",reason:"pool_exhausted",message:"__REPAIR__"}),
  want:{bare:T("ent_db_unavailable_banner"),busy:T("ent_db_busy")}};
$("main").prepend(Object.assign(document.createElement("p"),{textContent:out.down}));
return out;
""".replace("__REPAIR__", REPAIR)  # page script: the sign-in sentence for a database that is down, silent and busy
BANNER_ARM = r"""
window.__fake["GET /intake/api/storage"]=()=>({status:503,json:{error:"ent_db_unavailable",reason:"policy_missing",message:"__REPAIR__"}});
""".replace("__REPAIR__", REPAIR)  # transport control: one page read finds the access rules missing
BANNER = r"""
api("storage").catch(()=>{});
await until(()=>$(".ent-db-banner"),"the database banner");
return {text:$(".ent-db-banner").textContent};
"""  # page script: the database banner of the web app


def test_the_hub_pages_sign_in_keeps_the_servers_repair_command(hub, tmp_path):  # noqa: F811
    out = drive(hub, tmp_path, "sign_in_down", SIGN_IN_DOWN)
    assert out["down"] == REPAIR, out
    assert out["bare"] == out["want"]["bare"] and out["busy"] == out["want"]["busy"], out


@pytest.mark.parametrize("served_web", ["waiting"], indirect=True)
def test_the_web_apps_banner_keeps_the_servers_repair_command(served_web, tmp_path):  # noqa: F811
    out = drive_web(served_web.url, tmp_path, BANNER, BANNER_ARM)
    assert REPAIR in out["text"], out


# ----- C14
BUZZER = r"""
await pageUp();
await unlockWithCode();
location.hash="#devices/reader-__TID__";
const select=await until(()=>$("select[name=buzzer_low]"),"the reader's settings");
const form=select.closest("form");
const first=select.selectedOptions[0].textContent;
const posts=()=>calls("/settings").filter(c=>c.key.startsWith("POST")).map(c=>JSON.parse(c.body).buzzer_low);
select.value="off";select.dispatchEvent(new Event("input",{bubbles:true}));select.dispatchEvent(new Event("change",{bubbles:true}));
btnIn(form,T("devices_settings_save")).click();
const dlg=await maybe(()=>$$("dialog[open]").find(d=>!d.contains(form)&&btnIn(d,T("devices_settings_save"))),30);
if(dlg)btnIn(dlg,T("devices_settings_save")).click();
await maybe(()=>posts().length===1&&!$$("dialog[open]").some(d=>!d.contains(form)),30);
await maybe(()=>select.options.length===2,50);
select.scrollIntoView();
return {first,posts:posts(),after:[...select.options].map(o=>o.value)};
"""  # page script: the reader's buzzer polarity as shown, then Off saved


def test_a_buzzer_setting_with_no_value_is_not_shown_as_off_and_off_can_be_sent(hub, tmp_path):  # noqa: F811
    tid, _ = reader_tokens.TokenStore().issue("Workshop")
    out = drive(hub, tmp_path, "buzzer_low", BUZZER.replace("__TID__", tid))
    assert out["first"] == T("devices_setting_as_on_reader"), out
    assert out["posts"] == [False] and out["after"] == ["on", "off"], out
    assert {s["id"]: s["value"] for s in reader_config.listing(tid)}["buzzer_low"] is False


# ----- C17
UNDO = r"""
await pageUp();
await unlockWithCode();
location.hash="#logs";
(await until(()=>$(".logs__activity [data-action=undo]"),"an undo")).click();
const dlg=await until(()=>$("dialog[open]"),"the confirm dialog");
btnIn(dlg,T("activity_undo")).click();
const want=T("ent_db_unconfirmed");
await maybe(()=>$(".logs__activity").textContent.includes(want),50);
return {text:$(".logs__activity").textContent,want,again:!!btnIn(document.body,T("common_try_again"))};
"""  # page script: Undo of the last change on the activity list


def test_an_undo_without_an_answer_is_shown_as_unconfirmed(hub, monkeypatch, tmp_path):  # noqa: F811
    def lost(*args):
        raise InventoryError("no answer", unsure=True)

    monkeypatch.setattr(history_tab, "_call_undo", lost)
    events.write("spool.moved", {"type": "spool", "id": "1"}, "cli",
                 {"spool": "1", "before_location": "Shelf One", "after_location": "Shelf Two"})
    out = drive(hub, tmp_path, "undo_unsure", UNDO)
    assert out["want"] in out["text"] and not out["again"], json.dumps(out)
