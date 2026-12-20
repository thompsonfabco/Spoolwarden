import pytest
from test_hub_page_audit import hub_app  # noqa: F401  fixture the hub fixture depends on
from test_hub_presets_ui import hub
from w2c01_lib import drive

pytestmark=pytest.mark.browser_audit  # runs in the browser lane

ARM=r"""
window.fixture={on:true};
window.__patch["GET /setup/api/state"]=window.__patch["POST /setup/api/state"]=j=>{
 const mods=j.modules.filter(m=>m.name!=="print_management").map(m=>m.name==="enterprise"?{...m,on:true}:m);
 mods.push({name:"print_management",title:"Print management",description:"Synthetic fleet",on:true,needs:["enterprise"]});
 return {...j,modules:mods,enterprise:{user:{id:"fixture",display_name:"Fixture"},permissions:{"production.jobs.view":1}}};
};
const row=(open,pending)=>({recovery_hold:false,admission_open:open,active_attempts:0,pending_commands:pending,admitted_commands:0,uncertain_attempts:0,uncertain_commands:0,state:"DRAINING",draining:true,profile:"manual_core",capabilities:["core","manual_execution"],family_modules:[],work_orders_enabled:false,assignment_enabled:false,auto_start_enabled:false,analytics_enabled:false,metering_enabled:false,maintenance_schedule_enabled:false,environment_enabled:false});
window.rows=[row(true,0),row(false,1),null,null,null,row(null,0)];
window.step=0;
window.reads=[];
window.__fake["GET /setup/api/production/status"]=()=>{
 window.reads.push(window.step);
 return window.step===4?{status:503,json:{error:"Status fixture unavailable"}}:{json:window.rows[window.step]};
};
window.__fake["GET /setup/api/production/jobs"]=()=>({json:{jobs:[],more:false}});
"""  # ARM: page script that fakes the status replies and records every status read
BODY=r"""
await pageUp();
Object.defineProperty(document,"hidden",{get:()=>!!window.hid,configurable:true});
const vis=hidden=>{window.hid=hidden;document.dispatchEvent(new Event("visibilitychange"));};
const panel=()=>document.querySelector("section[data-production]");
const banner=()=>panel()?.querySelector(".banner__text")?.innerText??null;
const reads=()=>window.reads.length;
const out={};
location.hash="#production?view=queue";
await until(()=>panel()?.innerText.includes(T("prod_queue_empty"))&&reads()>=1,"first read");
const link=panel().querySelector(".subnav a"), href=link.getAttribute("href");
link.focus();
out.focused=document.activeElement===link;
vis(true);
window.step=1;
await sleep(10600);
out.hiddenReads=reads();
vis(false);
await until(()=>reads()>=2,"read on return");
await until(()=>banner()?.includes("closed and confirmed"),"closed banner");
await sleep(400);
out.returnReads=reads();
out.focus={href:document.activeElement?.getAttribute("href"),want:href,attached:!!document.activeElement?.isConnected};
window.step=5;
vis(true);vis(false);
await until(()=>banner()?.includes("closure not confirmed"),"unknown admission banner");
out.unknown=banner();
window.step=4;
vis(true);vis(false);
await until(()=>banner()?.includes(T("prod_status_unavailable")),"unavailable banner");
out.failed=banner();
const before=panel();
window.__hold["GET /setup/api/production/status"]=[];
location.hash="#production?view=reconciliation";
await until(()=>panel()&&panel()!==before&&panel().isConnected,"next view");
await sleep(500);
out.held=banner();
const left=reads();
await sleep(10600);
out.afterLeave=reads()-left;
(window.__hold["GET /setup/api/production/status"]||[]).forEach(f=>f());
return out;
"""  # BODY: page script that hides the tab, fails a read, leaves the page and samples banner, focus and reads
def test_status_polling(hub,tmp_path):
    out=drive(hub,tmp_path,"status_polling",BODY,ARM)
    assert out["focused"]
    assert out["hiddenReads"]==1, "the page read the status while hidden"
    assert out["returnReads"]==2, "the return did not give exactly one reading"
    assert out["focus"]["href"]==out["focus"]["want"] and out["focus"]["attached"], "a redraw lost the focused sub-navigation link"
    assert "closed and confirmed" not in out["unknown"], "an unknown admission was shown as closed"
    assert "cannot be read" in out["failed"]
    assert out["held"] is None or "confirmed" not in out["held"].replace("not confirmed",""), "an old closed answer was drawn after a failed read"
    assert out["afterLeave"]==0, "a page that was left kept reading"


LEAVE=r"""
await pageUp();
const active=new Set();
const add=document.addEventListener.bind(document), remove=document.removeEventListener.bind(document);
document.addEventListener=(kind,run,...rest)=>{if(kind==="visibilitychange")active.add(run);return add(kind,run,...rest);};
document.removeEventListener=(kind,run,...rest)=>{if(kind==="visibilitychange")active.delete(run);return remove(kind,run,...rest);};
const panel=()=>document.querySelector("section[data-production]");
const out={};
location.hash="#production?view=queue";
await until(()=>panel()&&window.reads.length>=1,"first page");
const first=panel();
out.open=active.size;
location.hash="#production?view=reconciliation";
await until(()=>panel()&&panel()!==first,"second page");
await sleep(100);
out.next=active.size;
location.hash="#features";
await until(()=>!panel(),"left");
await sleep(100);
out.left=active.size;
return out;
"""  # LEAVE: page script that counts the page's visibilitychange listeners, with no tab switch


def test_the_visibility_listener_ends_with_its_page(hub,tmp_path):
    out=drive(hub,tmp_path,"status_listener",LEAVE,ARM)
    assert out=={"open":1,"next":1,"left":0}


PARTS_ARM=ARM+r"""
window.full={...row(true,0),work_orders_enabled:true,auto_start_enabled:true,analytics_enabled:true};
const state=window.__patch["GET /setup/api/state"];
window.__patch["GET /setup/api/state"]=window.__patch["POST /setup/api/state"]=j=>{
 const s=state(j);
 s.enterprise.permissions={"production.jobs.view":1,"production.fleet.view":1,"production.analytics.view":1,"production.automation.disarm":2};
 return s;
};
window.down=false;
window.__fake["GET /setup/api/production/status"]=()=>{
 window.reads.push(window.down);
 return window.down?{status:503,json:{error:"Status fixture unavailable"}}:{json:window.full};
};
window.__fake["GET /setup/api/production/fleet"]=()=>({json:{printers:[],more:false}});
window.__fake["GET /setup/api/production/automation/status"]=()=>({status:503,json:{error:"Automation fixture unavailable"}});
"""  # PARTS_ARM: like ARM, with optional parts switched on and a status that can go down
OUTAGE=r"""
await pageUp();
const panel=()=>document.querySelector("section[data-production]");
const banner=()=>panel()?.querySelector(".banner__text")?.innerText??null;
const tabs=()=>[...panel().querySelectorAll(".subnav a")].map(a=>a.innerText.trim());
const look=()=>({tabs:tabs(),banner:banner(),bar:!!panel().querySelector("[data-automation-bar]")});
const open=async(hash)=>{
 const before=panel();
 location.hash=hash;
 await until(()=>panel()&&panel()!==before,hash);
};
const out={};
await open("#production");
await until(()=>banner()?.includes("closure not confirmed")&&look().bar,"status read");
out.up=look();
window.down=true;
document.dispatchEvent(new Event("visibilitychange"));
await until(()=>banner()?.includes(T("prod_status_unavailable")),"outage banner");
window.__hold["GET /setup/api/production/status"]=[];
await open("#production?view=queue");
out.queue=look();
await open("#production");
out.fleet=look();
const before=panel();
await window.refresh();
await until(()=>panel()!==before,"page drawn from a new state");
out.refreshed=look();
window.down=false;
const held=window.__hold["GET /setup/api/production/status"];
delete window.__hold["GET /setup/api/production/status"];
held.forEach(f=>f());
await open("#production?view=queue");
await until(()=>banner()?.includes("closure not confirmed"),"status back");
out.back=look();
return out;
"""  # OUTAGE: page script that opens pages while the status cannot be read and samples tabs, banner and automation bar


def test_pages_opened_during_an_outage_keep_their_tabs_and_show_it(hub,tmp_path):
    out=drive(hub,tmp_path,"status_outage",OUTAGE,PARTS_ARM)
    assert len(out["up"]["tabs"])==6 and out["up"]["bar"], out["up"]
    for stage in ("queue","fleet","refreshed"):
        assert out[stage]["tabs"]==out["up"]["tabs"], stage
        assert "cannot be read" in (out[stage]["banner"] or ""), stage
    assert out["fleet"]["bar"] and out["refreshed"]["bar"], "the automation panel disappeared"
    assert out["back"]["tabs"]==out["up"]["tabs"] and "cannot be read" not in out["back"]["banner"]
