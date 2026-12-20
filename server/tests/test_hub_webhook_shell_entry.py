"""The webhook form on the mounted General group leaves the page when the permission falls to read-only, and a new one opens when it returns."""
import pytest
from test_hub_page_audit import hub_app
from test_hub_presets_ui import hub
from w2c01_lib import drive, DRIVER

# page prelude: refuse every webhook write and every request off this origin
ARM=r"""
window.blocked=[];
const baseFetch=window.fetch.bind(window);
window.fetch=(u,i={})=>{
 const url=new URL(u.url||u,location.href);
 if(url.origin!==location.origin||(url.pathname==="/setup/api/webhooks"&&(i.method||u.method||"GET")!=="GET")){
   window.blocked.push(url.pathname);return Promise.reject(Error("blocked"));
 }
 return baseFetch(u,i);
};
"""
# page script: the form on the real General group through GET and POST state replies at permission 2, 1, 2
SCRIPT=r"""
await pageUp();
await unlockWithCode();
await sleep(450);
const core=await import("/setup/setup_core.js");
const mode=MODE, path="/setup/api/webhooks", read="GET "+path;
const out={states:[],requests:[],locks:0};
let level=2,version=3;
document.addEventListener("sw:lock",e=>{if(e.detail==="locked")out.locks++});
for(const verb of ["GET","POST"]){
 window.__patch[verb+" /setup/api/state"]=j=>{
   const user={username:"operator"};
   out.states.push([verb,level]);
   return {...j,enterprise:{...j.enterprise,enabled:true,rbac:true,user,login_required:false,restricted:false,permissions:{"system.settings":level}},enterprise_user:user};
 };
}
window.__fake[read]=()=>{
 out.requests.push([level,version]);
 return {json:{rules:[{id:"w1",version,url:"https://hooks.example.test/v"+version,enabled:true,kinds:["backup.finished"]}],kinds:["backup.finished"],deliveries:[]}};
};
const general=()=>document.querySelector("#set-general");
const panel=()=>Array.from(document.querySelectorAll("main summary")).find(x=>x.textContent.includes(T("hook_title")))?.parentElement;
const refresh=async value=>{
 level=value;
 await window.refresh();
 await until(()=>core.getState().enterprise?.permissions?.["system.settings"]===value,"refreshed level");

 await sleep(420);
};
const snapshot=()=>{
 const p=panel();
 return {level:core.getState().enterprise.permissions["system.settings"],lock:SW.lock.state,panel:!!p,open:!!p?.open,
   listed:document.querySelector("main").textContent.includes("hooks.example.test/v3"),
   current:document.querySelector("main").textContent.includes("hooks.example.test/v4"),
   input:!!p?.querySelector("input"),draft:[...document.querySelectorAll("main input")].some(x=>x.value.includes("hooks.example.test/draft")),
   save:!!(p&&btnIn(p,T("hook_save"))),visible:!!p?.getClientRects().length,reads:calls(read).length};
};
try{
 await refresh(2);location.hash="#settings/general";
 await until(()=>general()&&panel(),"mounted General");await sleep(450);
 const original=panel();
 const delay=mode.startsWith("late"), pending=delay?(window.__hold[read]=[]):[];
 original.open=true;
 if(delay){
   await until(()=>pending.length===1,"held read");
   delete window.__hold[read];
 }else{
   const edit=await until(()=>btnIn(original,T("common_edit")),"loaded subscription");
   if(mode==="dirty"){edit.click();typeInto($("input",original),"https://hooks.example.test/draft");}
 }
 out.before=snapshot();
 await refresh(1);out.denied=snapshot();out.detached=!original.isConnected;
 if(mode==="late-denied"){pending.shift()();await sleep(350);out.late=snapshot();}
 version=4;await refresh(2);
 out.returned=snapshot();
 const fresh=await until(panel,"restored panel");
 if(fresh.open){fresh.open=false;await sleep(150);}
 fresh.open=true;
 await until(()=>fresh.textContent.includes("hooks.example.test/v4"),"current entry");
 if(mode==="late-restored"){pending.shift()();await sleep(350);}
 out.final=snapshot();
 out.privateDetached={connected:original.isConnected,listed:original.textContent.includes("hooks.example.test/v3"),input:!!original.querySelector("input")};
}catch(e){out.error=String(e).slice(0,150);}
out.blocked=window.blocked;out.posts=calls("POST "+path).length;
return out;
"""

@pytest.mark.browser_audit
@pytest.mark.parametrize("mode",["empty","dirty","late-denied","late-restored"])
def test_shell(hub,tmp_path,mode):
    o=drive(hub,tmp_path,mode,SCRIPT.replace("MODE",repr(mode)),ARM)
    assert "error" not in o and not o["blocked"] and not o["locks"] and not o["posts"]
    assert o["before"]["visible"] and o["before"]["open"] and o["before"]["level"]==2
    assert o["before"]["draft"]==(mode=="dirty")
    assert o["before"]["input"]==o["before"]["listed"]==(not mode.startswith("late"))
    # Connected controls are checked in the mounted samples below.
    for stage in ("denied","late") if "late" in o else ("denied",):
        v=o[stage]
        assert v["level"]==1 and v["lock"]=="unlocked" and not any(v[k] for k in ("panel","input","save","listed","draft"))
    assert o["requests"]==[[2,3],[2,4]]
    v=o["final"]
    assert v["level"]==2 and v["lock"]=="unlocked" and all(v[k] for k in ("visible","open","current","input","save"))
    assert not v["listed"] and not v["draft"]

