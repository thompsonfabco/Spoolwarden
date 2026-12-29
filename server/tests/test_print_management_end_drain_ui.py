"""The Production page names the command that ends a drain and offers the button to those who may switch features."""
import pytest
from test_hub_page_audit import hub_app  # noqa: F401  fixture the hub fixture depends on
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

pytestmark = pytest.mark.browser_audit  # runs in the browser lane

ARM = r"""
window.navFixture={level:1,draining:true};
const f=window.navFixture;
window.__patch["GET /setup/api/state"]=window.__patch["POST /setup/api/state"]=j=>{
 const mods=j.modules.filter(m=>m.name!=="print_management").map(m=>m.name==="enterprise"?{...m,on:true}:m);
 mods.push({name:"print_management",title:"Print management",description:"Synthetic fleet",on:true,needs:["enterprise"]});
 return {...j,modules:mods,enterprise:{user:{id:"fixture",display_name:"Fixture"},permissions:{"production.jobs.view":1,"system.features":f.level}}};
};
window.__fake["GET /setup/api/production/status"]=()=>({json:{state:f.draining?"DRAINING":"ENABLED/DISARMED",draining:f.draining,admission_open:false,recovery_hold:false,profile:"manual_core",capabilities:f.capabilities||["core","manual_execution"],active_attempts:2,uncertain_attempts:1}});
window.__fake["GET /setup/api/production/jobs"]=()=>({json:{jobs:[],more:false}});
window.posts=0;
window.__fake["POST /setup/api/print-management/end-drain"]=()=>{
 if(!window.posts++)return {status:409,json:{error:"no",code:"print_end_drain_pending"}};
 f.draining=false;
 return {json:{ok:true,changed:true}};
};
"""  # ARM: page script that fakes the status and the two replies of ending a drain
BODY = r"""
await pageUp();
await unlockWithCode();
const panel=()=>$("[data-production]");
const open=async()=>{location.hash="#features";await until(()=>$('[data-key="print_management"]'),"Features");
 location.hash="#production?view=queue";return until(()=>panel()&&$(".banner__text",panel()),"the banner");};
const banner=(await open()).innerText;
const viewer=!!$("[data-end-drain]");
window.navFixture.level=2;
S.enterprise.permissions["system.features"]=2;
await open();
(await until(()=>$("[data-end-drain]"),"the button")).click();
const refused=await until(()=>panel().innerText.includes(T("prod_drain_end_refused"))&&panel().innerText,"the refusal");
$("[data-end-drain]").click();
const after=await until(()=>!$("[data-end-drain]")&&($(".banner__text",panel())?.innerText||""),"the closed intake");
return {banner,viewer,posts:window.posts,after};
"""  # BODY: page script that reads the banner, then presses the button twice


def test_the_banner_names_the_command_and_ends_the_drain(hub, tmp_path):
    result = drive(hub, tmp_path, "end_drain", BODY, ARM)
    assert "print-management end-drain" in result["banner"]
    assert "assigned plates included: 3." in result["banner"]
    assert not result["viewer"] and result["posts"] == 2
    assert "admission-anchor --open-intake" in result["after"]


OBSERVE = r"""
await pageUp();
await unlockWithCode();
window.navFixture.level=2;
window.navFixture.capabilities=["core"];
window.posts=1;
location.hash="#features";await until(()=>$('[data-key="print_management"]'),"Features");
S.enterprise.permissions["system.features"]=2;
location.hash="#production?view=queue";
(await until(()=>$("[data-end-drain]"),"the button")).click();
const said=await until(()=>$(".toasts")?.innerText.includes(T("prod_drain_ended_observe"))&&$(".toasts").innerText,"the notice");
await until(()=>!$("[data-end-drain]"),"the end");
await new Promise(done=>setTimeout(done,500));
return {said,banner:!!$("[data-production] .banner__text"),closed:T("prod_drain_ended_observe")};
"""  # OBSERVE: page script that ends the drain of a Hub whose profile only observes


def test_an_observing_hub_is_offered_no_intake_to_open(hub, tmp_path):
    result = drive(hub, tmp_path, "end_drain_observe", OBSERVE, ARM)
    assert result["closed"] in result["said"] and "--open-intake" not in result["said"] and "--open-intake" not in result["closed"]
    assert not result["banner"]
