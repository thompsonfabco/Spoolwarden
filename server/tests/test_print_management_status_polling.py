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
