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
window.step=0;
window.__fake["GET /setup/api/production/status"]=()=>({json:window.rows[window.step]});
window.__fake["GET /setup/api/production/jobs"]=()=>({json:{jobs:[],more:false}});
document.addEventListener("prod-status-updated",e=>{
 const banner=e.target.querySelector(".banner__text");
 window.received.push({step:window.step, panel:e.target, status:e.detail, banner:banner?.innerText});
},true);
"""  # ARM: page script that fakes the status replies and records the status events
BODY=r"""
await pageUp();
const out=[];
for(let i=0;i<3;i++){
 location.hash="#features";
 await until(()=>$('[data-key="print_management"]'),"Features");
 window.step=i;
 const n=window.received.length;
 location.hash="#production?view=queue";
 const event=await until(()=>window.received.slice(n).find(e=>e.step===i&&e.panel.isConnected),"fresh status "+i);
 const panel=await until(()=>event.panel.isConnected&&event.panel.innerText.includes(T("prod_queue_empty"))&&event.panel,"fresh queue "+i);
 const b=$(".banner__text",panel);
 out.push({index:i,status:event.status,banner:event.banner,settled:b?.innerText,visible:!!b?.getClientRects().length,panel:panel.innerText});
}
return {out,writes:window.__calls.filter(c=>/^POST .*api\/(modules|production|apply)/.test(c.key)).map(c=>c.key)};
"""  # BODY: page script that drives the Queue page and samples the banner
def test_drain_banner(hub,tmp_path):
    import json
    result=drive(hub,tmp_path,"drain_banner",BODY,ARM)
    assert not result["writes"]
    stages=result["out"]
    assert [s["status"] for s in stages]==json.loads(r"""[{"recovery_hold":false,"admission_open":true,"active_attempts":0,"pending_commands":0,"admitted_commands":0,"uncertain_attempts":0,"uncertain_commands":0,"state":"DRAINING","draining":true,"profile":"manual_core","capabilities":["core","manual_execution"],"family_modules":[],"work_orders_enabled":false,"assignment_enabled":false,"auto_start_enabled":false,"analytics_enabled":false,"metering_enabled":false,"maintenance_schedule_enabled":false,"environment_enabled":false},{"recovery_hold":false,"admission_open":false,"active_attempts":0,"pending_commands":0,"admitted_commands":0,"uncertain_attempts":0,"uncertain_commands":0,"state":"DRAINING","draining":true,"profile":"manual_core","capabilities":["core","manual_execution"],"family_modules":[],"work_orders_enabled":false,"assignment_enabled":false,"auto_start_enabled":false,"analytics_enabled":false,"metering_enabled":false,"maintenance_schedule_enabled":false,"environment_enabled":false},{"recovery_hold":true,"admission_open":false,"active_attempts":0,"pending_commands":0,"admitted_commands":0,"uncertain_attempts":0,"uncertain_commands":0,"state":"DRAINING","draining":true,"profile":"manual_core","capabilities":["core","manual_execution"],"family_modules":[],"work_orders_enabled":false,"assignment_enabled":false,"auto_start_enabled":false,"analytics_enabled":false,"metering_enabled":false,"maintenance_schedule_enabled":false,"environment_enabled":false}]""")
    assert all(s["visible"] and s["banner"]==s["settled"] and "Pending: 0" in s["settled"] for s in stages)
    print("open vs closed",stages[0]["settled"]!=stages[1]["settled"],"hold vs closed",stages[2]["settled"]!=stages[1]["settled"])
    assert len({s["settled"] for s in stages})==3,"drain banner does not distinguish open, closed and held states"
    assert "closure not confirmed" in stages[0]["settled"] and "confirmed" not in stages[1]["settled"].replace("closed and confirmed","")
    assert "closed and confirmed" in stages[1]["settled"] and "Recovery hold" in stages[2]["settled"]
