"""The webhook form of Settings > General follows the Hub permission: when it falls to read-only the open form loses its list, draft and Save and a late reply shows nothing."""
import pytest
from test_hub_page_audit import hub_app
from test_hub_presets_ui import hub
from test_hub_webhook_form import COMMON
from w2c01_lib import drive,DRIVER

# page script: one open webhook form through a permission drop and its return
SCRIPT=r"""
await unlockWithCode();
const rw={...allowed,rbac:true};
const ro={...rw,permissions:{"system.settings":1}};
const hooks=panel(rw);
document.body.append(hooks);
let locks=0;
document.addEventListener("sw:lock",e=>{if(e.detail==="locked")locks++;});
const key="POST "+path;
let version=3;
window.__fake["GET "+path]=()=>({json:{rules:[{...entry,version,url:"https://hooks.example.test/v"+version}],kinds:entry.kinds,deliveries:[]}});
window.__fake[key]=()=>({json:{signing_key:"synthetic-marker-"+version}});
const snapshot=()=>({rw:core.getState().enterprise.permissions["system.settings"],connected:hooks.isConnected,open:hooks.open,
 input:!!$("input",hooks),draft:$("input",hooks)?.value.endsWith("/draft")||false,
 listed:hooks.textContent.includes("hooks.example.test/v"),marker:hooks.textContent.includes("synthetic-marker-"),
 reads:calls("GET "+path).length,posts:calls(key).length,lock:SW.lock.state});
const open=async()=>{
 hooks.open=true;
 const edit=await until(()=>btnIn(hooks,T("common_edit")),"subscription");
 edit.click();
 typeInto($("input",hooks),"https://hooks.example.test/draft");
};
const renew=async()=>{
 hooks.open=false;
 await sleep(120);
 await open();
};
const sendHeld=async()=>{
 const pending=window.__hold[key]=[];
 btnIn(hooks,T("hook_save")).click();
 await until(()=>pending.length===1,"held subscription save");
 delete window.__hold[key];
 return pending[0];
};
const out={};
await open();
out.initial=snapshot();
session(ro);
await sleep(180);
out.idleDenied=snapshot();
btnIn(hooks,T("hook_save"))?.click();
await sleep(180);
out.afterDeniedClick=snapshot();
session(rw);
version=4;
await renew();
out.recovered=snapshot();
const first=await sendHeld();
session(ro);
first();
await sleep(250);
out.deniedReply=snapshot();
session(rw);
version=5;
await renew();
const second=await sendHeld();
session(ro);
await sleep(180);
out.pendingDenied=snapshot();
session(rw);
version=6;
second();
await sleep(350);
out.restoredReply=snapshot();
await renew();
out.final=snapshot();
out.version=calls(key).map(c=>JSON.parse(c.body).version);
out.locks=locks;
return out;
"""
@pytest.mark.browser_audit
def test_same_open_form_entitlement_cycle(hub,tmp_path):
    result=drive(hub,tmp_path,"entitlement",COMMON+SCRIPT)
    assert result["locks"]==0 and result["final"]["lock"]=="unlocked"
    assert result["afterDeniedClick"]["posts"]==0
    assert result["recovered"]["input"] and result["final"]["input"]
    assert result["version"]==[4,5]
    assert not result["deniedReply"]["marker"] and not result["deniedReply"]["input"]
    assert not result["final"]["marker"]
    assert not result["idleDenied"]["listed"] and not result["idleDenied"]["draft"], "revoked session still displays subscription and draft"
    assert not result["restoredReply"]["marker"], "prior save result surfaced after entitlement cycle"
