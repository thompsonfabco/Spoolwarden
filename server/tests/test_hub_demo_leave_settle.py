"""After the banner's Leave demo the Settings Leave demo button is gone at once and stays gone through a refresh and a reload."""
import pytest
from test_hub_page_audit import hub_app
from test_hub_presets_ui import hub
from w3c01c_lib import drive
from spoolwarden import updates

# page prelude: the state, the first-run offer and the demo switch of the Hub are simulated; the page's own controls run
ARM = """
window.mix={active:!sessionStorage.off, flag:false, first:true, leaves:[]};
window.__patch["GET /setup/api/state"]=window.__patch["POST /setup/api/state"]=j=>{
 const {demo_available,...rest}=j;
 return {...rest,demo:mix.active,...(mix.flag===null?{}:{demo_available:mix.flag})};
};
window.__fake["GET /setup/api/start"]=()=>({json:{show:true,done:0,total:2,hidden:false,finished:false,steps:[],
 first_run:mix.first?{options:[{id:'add',line:'Add',target:'web:add'},{id:'sample',line:'Sample'}]}:null}});
window.__fake["POST /setup/api/demo"]=c=>{
 mix.active=JSON.parse(c.body).on; mix.leaves.push(mix.active); sessionStorage.off="1";
 return {json:{ok:true,demo:mix.active}};
};
"""
# page script: banner Leave, then samples of the Settings button over 3 s, a focus try, a refresh and a reload
CROSS = """
const saved=sessionStorage.trace;
if(!saved) location.hash='#overview';
await pageUp();
if(!saved) await unlockWithCode();
const action=k=>$('[data-action="'+k+'"]');
const settings=async()=>{
 location.hash='#settings/general';
 await until(()=>$('.settings__group[data-id="general"]'),'General');
};
if(!saved) await settings(); else await until(()=>$('.settings__group[data-id="general"]'),'reloaded general');
if(!saved) await until(()=>action('leave-demo') && action('settings-leave-demo'),'two actions');
await sleep(350);
function sample(){
 const node=action("settings-leave-demo"),r=node?.getBoundingClientRect();
 return {time:performance.timeOrigin+performance.now(),viewport:[innerWidth,innerHeight],scroll:scrollY,
 focused:!!node&&node===document.activeElement,tab:node?.tabIndex,disabled:node?.disabled,
 states:window.__calls.filter(c=>c.key.endsWith('/api/state')).length,active:S.demo,flag:S.demo_available??null,hasFlag:Object.hasOwn(S,'demo_available'),
    hash:location.hash,banner:!!$('.demo-bar'),leave:!!action('leave-demo'),dialog:!!$('dialog[open]'),
    button:!!node,visible:!!(r?.width && r.height && getComputedStyle(node).visibility==='visible'),
    rect:r?[r.x,r.y,r.width,r.height]:null,enabled:!!node&&!node.matches(':disabled,[aria-disabled=true]')&&!node.closest('[inert]'),
    offer:!!action('settings-try-demo')};
}
const before=sample();

const writes=()=>window.__calls.filter(c=>c.key==="POST /setup/api/start").length;
if(saved) return {...JSON.parse(saved),reloaded:before,type:performance.getEntriesByType('navigation')[0].type,extra:mix.leaves,extraWrites:writes()};
action('leave-demo').click();
const confirm=await until(()=>$('dialog[open]') && btnIn($('dialog[open]'),T('demo_leave')),'confirm');
confirm.click();
await until(()=>S.demo===false && !$('dialog[open]'),'off');
const start=performance.timeOrigin+performance.now(), samples=[];
for(const t of [750,1500,3000]){
 await sleep(Math.max(0,t+start-performance.timeOrigin-performance.now()));
 samples.push(sample());
}
const residual=action('settings-leave-demo');
residual?.scrollIntoView({block:'center',behavior:'instant'});
residual?.focus({preventScroll:true});
await sleep(100);
const focus=sample();
await refresh();
await sleep(750);
const after=sample();
sessionStorage.trace=JSON.stringify({before,start,samples,focus,after,leaves:mix.leaves,writes:writes()});
return {reload:true};
"""

def test_settle(hub,tmp_path,monkeypatch):
    import w2c01_lib as lib
    import json
    base=lib.DRIVER
    code=base.read_text()
    call=next(s for s in code.splitlines() if 'const r = await send("Runtime.evaluate"' in s)
    follow="""
    if (!r.exceptionDetails && r.result.value?.reload) {
      const id=(await send("Page.getFrameTree")).frameTree.frame.loaderId;
      await send("Page.reload");
      const deadline=performance.now()+20000;
      while(true) {
        if(performance.now()>deadline) throw Error("reload timeout");
        await sleep(50);
        if ((await send("Page.getFrameTree")).frameTree.frame.loaderId!==id &&
           (await send("Runtime.evaluate",{expression:"document.readyState",returnByValue:true})).result.value==="complete") break;
      }
      RECHECK
    }
    """
    local=base.with_name("demo_leave_settle_driver.mjs")      # the driver with a reload step, removed after the run
    local.write_text(code.replace(call,call.replace("const r =", "let r =")+follow.replace("RECHECK",call.replace("const r =", "r ="))))
    monkeypatch.setattr(lib,"DRIVER",local)
    try:
        r=drive(hub,tmp_path,"settle",CROSS,ARM)
    finally:
        local.unlink(missing_ok=True)
    print(json.dumps(r),flush=True)
    assert r["leaves"]==[False] and not r["extra"] and not r["writes"] and not r["extraWrites"]
    assert r["before"]["active"] and r["before"]["banner"] and r["before"]["enabled"]
    assert r["type"]=="reload" and r["after"]["states"]>r["focus"]["states"]
    for obs in [*r["samples"],r["focus"],r["after"],r["reloaded"]]:
        assert not obs["active"] and not obs["banner"] and obs["flag"] is False and obs["hash"]=="#settings/general"
    assert not any(obs["enabled"] and obs["visible"] for obs in [*r["samples"],r["after"],r["reloaded"]])

