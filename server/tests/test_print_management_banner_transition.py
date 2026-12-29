import pytest
from test_hub_page_audit import hub_app  # noqa: F401  fixture the hub fixture depends on
from test_hub_presets_ui import hub
from w2c01_lib import drive

pytestmark=pytest.mark.browser_audit  # runs in the browser lane

ARM=r"""
window.navFixture={pending:1,draining:false,allowed:true,on:true};
const f=window.navFixture;
window.__patch["GET /setup/api/state"]=window.__patch["POST /setup/api/state"]=j=>{
 const mods=j.modules.filter(m=>m.name!=="print_management").map(m=>m.name==="enterprise"?{...m,on:true}:m);
 mods.push({name:"print_management",title:"Print management",description:"Synthetic fleet",on:f.on,needs:["enterprise"]});
 return {...j,modules:mods,enterprise:{user:{id:"fixture",display_name:"Fixture"},permissions:{"production.jobs.view":Number(f.allowed)}}};
};
window.received=[];
window.rows=[{"recovery_hold":false,"admission_open":true,"active_attempts":0,"pending_commands":0,"admitted_commands":0,"uncertain_attempts":0,"uncertain_commands":0,"state":"DRAINING","draining":true,"profile":"manual_core","capabilities":["core","manual_execution"],"family_modules":[],"work_orders_enabled":false,"assignment_enabled":false,"auto_start_enabled":false,"analytics_enabled":false,"metering_enabled":false,"maintenance_schedule_enabled":false,"environment_enabled":false},{"recovery_hold":false,"admission_open":false,"active_attempts":0,"pending_commands":0,"admitted_commands":0,"uncertain_attempts":0,"uncertain_commands":0,"state":"DRAINING","draining":true,"profile":"manual_core","capabilities":["core","manual_execution"],"family_modules":[],"work_orders_enabled":false,"assignment_enabled":false,"auto_start_enabled":false,"analytics_enabled":false,"metering_enabled":false,"maintenance_schedule_enabled":false,"environment_enabled":false},{"recovery_hold":true,"admission_open":false,"active_attempts":0,"pending_commands":0,"admitted_commands":0,"uncertain_attempts":0,"uncertain_commands":0,"state":"DRAINING","draining":true,"profile":"manual_core","capabilities":["core","manual_execution"],"family_modules":[],"work_orders_enabled":false,"assignment_enabled":false,"auto_start_enabled":false,"analytics_enabled":false,"metering_enabled":false,"maintenance_schedule_enabled":false,"environment_enabled":false}];
window.rows.push({...window.rows[2],pending_commands:1});
window.step=0;
window.requests=[];
window.__fake["GET /setup/api/production/status"]=()=>{
 const step=window.step;
 window.requests.push({step,ms:Math.round(performance.now())});
 return step===4?{status:503,json:{error:"Status fixture unavailable"}}:{json:window.rows[step]};
};
window.__fake["GET /setup/api/production/jobs"]=()=>({json:{jobs:[],more:false}});
document.addEventListener("prod-status-updated",e=>{
 window.received.push({step:window.step,status:e.detail});
},true);
"""  # ARM: page script that fakes the status replies and records the status events
BODY=r"""
await pageUp();
const panel=()=>document.querySelector("section[data-production]");
const samples=[];
const start=performance.now();
const stamp=(label,prior)=>{
 const root=panel(), banner=$(".banner__text",root);
 samples.push({label,step:window.step,ms:Math.round(performance.now()-start),hash:location.hash,
  same:root===prior,priorAttached:prior.isConnected,statusReads:window.requests.length,events:window.received.length,
  banner:banner?.innerText??null,visible:!!banner?.getClientRects().length,
  actions:$$(".banner a,.banner button",root).map(el=>[el.innerText,el.getAttribute("href")]),
  links:$$("a",root).map(el=>[el.innerText,el.getAttribute("href")]),
  text:root.innerText});
};
const queue=()=>until(()=>panel()?.innerText.includes(T("prod_queue_empty"))&&panel(),"empty Queue");
location.hash="#production?view=queue";
const first=await queue();
await until(()=>window.received.length,"initial state");
stamp("initial",first);
for (const [step,label,ms] of [[1,"closed",450],[2,"hold",450],[3,"guard",10500]]) {
 window.step=step;
 await sleep(ms);
 stamp(label,first);
}
const ordinary=async(step,label)=>{
 const previous=panel();
 window.step=step;
 await globalThis.refresh();
 await queue();
 await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
 stamp(label,previous);
};
await ordinary(3,"refresh guard");
await ordinary(4,"failed refresh");
await ordinary(2,"recovered zero");
return {samples,requests:window.requests,received:window.received,
 writes:window.__calls.filter(c=>/^POST .*api\/(settings|modules|production|apply|job)/.test(c.key)).map(c=>c.key)};
"""  # BODY: page script that drives the Queue page and samples the banner
def test_transition(hub,tmp_path):
    result=drive(hub,tmp_path,"transition",BODY,ARM)
    assert not result["writes"]
    first,closed,held,guard,refresh,failure,recovery=result["samples"]
    assert all(s["hash"]=="#production?view=queue" for s in result["samples"])
    assert all(s["same"] for s in (closed,held,guard))
    assert "Pending: 1" in refresh["banner"] and "Pending: 0" in recovery["banner"]
    assert failure["events"] == refresh["events"]
    assert failure["banner"] or "unavailable" in failure["text"].lower(), "failed status refresh silently removed drain guidance"
    assert "Pending: 1" in guard["banner"], "mounted Queue did not receive the nonzero guard"
