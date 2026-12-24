"""The page of the print file clean-up (D782) in the browser: the warning before a smaller number, and a cleaned job."""
import json

import pytest
from test_hub_page_audit import hub_app  # noqa: F401  fixture the hub fixture depends on
from test_hub_presets_ui import hub
from w2c01_lib import drive

pytestmark = pytest.mark.browser_audit  # runs in the browser lane

ARM = r"""
window.__patch["GET /setup/api/state"]=window.__patch["POST /setup/api/state"]=j=>{
 const mods=j.modules.filter(m=>m.name!=="print_management").map(m=>m.name==="enterprise"?{...m,on:true}:m);
 mods.push({name:"print_management",title:"Print management",description:"Synthetic fleet",on:true,needs:["enterprise"]});
 return {...j,modules:mods,enterprise:{user:{id:"fixture",display_name:"Fixture"},permissions:window.perms}};
};
window.perms={"production.jobs.view":1,"production.settings.manage":2};
window.days=0;
window.__fake["GET /setup/api/production/status"]=()=>({status:503,json:{error:"Status fixture unavailable"}});
window.__fake["GET /setup/api/production/jobs"]=()=>({json:{jobs:[],more:false}});
window.__fake["GET /setup/api/production/file-retention"]=call=>({json:{keep_days:window.days,last_run:"2026-12-20T03:00:00+00:00",
 last_files:4,last_bytes:2500000,next_run:"2026-12-21T03:00:00+00:00",may_change:true,min_days:7,max_days:3650,in_database:true,
 ...(call.url.includes("keep_days=")?{preview:{files:12,bytes:3400000000}}:{})}});
window.__fake["POST /setup/api/production/file-retention"]=call=>{window.days=JSON.parse(call.body).keep_days;return {json:{keep_days:window.days}};};
window.__fake["GET /setup/api/production/jobs/J1"]=()=>({json:{id:"J1",state:"completed",owner_id:"o-1",revision:1,
 file_cleaned_at:"2026-12-20T03:00:00+00:00"}});
"""  # ARM: the settings right, and the clean-up's and one job's routes answered by the test
PAGE = r"""
await pageUp();
const box=()=>document.querySelector("[data-print-files]");
const field=()=>box()?.querySelector("[name=keep_days]");
const dialog=()=>document.querySelector("dialog[open]");
const calls=key=>window.__calls.filter(c=>c.key===key+" /setup/api/production/file-retention");
const posts=()=>calls("POST").map(c=>JSON.parse(c.body).keep_days);
const press=value=>{field().value=value;field().dispatchEvent(new Event("input",{bubbles:true}));
 box().querySelector('[data-action="print-files-save"]').click();};
const choose=confirm=>[...dialog().querySelectorAll("button")].find(b=>(b.innerText.trim()===T("prod_files_confirm"))===confirm&&b.innerText.trim()).click();
const out={};
location.hash="#production?view=files";
await until(()=>box()&&field(),"page");
out.tab=!!document.querySelector('.subnav a[href*="view=files"]');
out.text=box().innerText;
press("3"); await sleep(300);
out.bad=box().innerText; out.badPosts=posts().length;
press("30"); await until(dialog,"warning before the first number");
out.warning=dialog().innerText; out.asked=calls("GET").at(-1).url; out.early=posts().length;
choose(false); await until(()=>!dialog(),"cancelled"); await sleep(200);
out.cancelled=posts().length;
press("30"); await until(dialog,"warning again"); choose(true);
await until(()=>posts().length===1&&!dialog()&&box().innerText.includes(T("prod_files_saved")),"saved");
out.saved=box().innerText;
press("60"); await until(()=>posts().length===2,"a larger number"); out.largerDialog=!!dialog();
await until(()=>field()?.value==="60"&&box().innerText.includes(T("prod_files_now_days",{days:60})),"redrawn");
press("45"); await until(dialog,"smaller number"); choose(true); await until(()=>posts().length===3&&!dialog(),"smaller saved");
await until(()=>field()?.value==="45","redrawn");
press("0"); await until(()=>posts().length===4,"for ever"); out.zeroDialog=!!dialog();
out.posts=posts();
location.hash="#production?view=job&id=J1";
await until(()=>document.body.innerText.includes(T("prod_files_cleaned_label")),"job page");
out.job=document.querySelector("section[data-production]").innerText;
return out;
"""  # PAGE: page script that saves numbers through the warning and opens a job whose file went
NO_RIGHT = r"""
await pageUp();
location.hash="#production?view=files";
await until(()=>document.querySelector("[data-print-files]"),"page");
await sleep(300);
return {text:document.querySelector("[data-print-files]").innerText,denied:T("prod_denied"),
 tab:!!document.querySelector('.subnav a[href*="view=files"]'),field:!!document.querySelector("[name=keep_days]")};
"""  # NO_RIGHT: page script that opens the page without the settings right


def test_the_page_warns_before_files_would_go(hub, tmp_path):
    out = drive(hub, tmp_path, "print_files", PAGE, ARM)
    assert out["tab"]
    assert "Print files are kept for ever." in out["text"] and "4 files" in out["text"] and "2 MB" in out["text"]
    assert "The database does not get smaller on the disk; the next backup does." in out["text"]
    assert "7 to 3650 days" in out["text"] and "latest job that used the file" in out["text"]
    assert out["badPosts"] == 0 and "7 to 3650" in out["bad"]
    assert "Remove files after 30 days?" in out["warning"]
    assert "would remove 12 files and free 3.4 GB. This cannot be undone." in out["warning"]
    assert out["asked"].endswith("keep_days=30") and out["early"] == 0 and out["cancelled"] == 0
    assert not out["largerDialog"] and not out["zeroDialog"]
    assert out["posts"] == [30, 60, 45, 0], json.dumps(out["posts"])
    assert "The job and its history are kept. Upload the same file again to print it." in out["job"]


def test_the_page_is_closed_without_the_settings_right(hub, tmp_path):
    arm = ARM + 'window.perms={"production.jobs.view":1,"production.settings.manage":0};'
    out = drive(hub, tmp_path, "print_files_denied", NO_RIGHT, arm)
    assert out["denied"] in out["text"] and not out["tab"] and not out["field"]
