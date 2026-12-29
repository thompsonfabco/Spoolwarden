"""Leave demo from the banner or from Settings leaves no Settings Leave demo button, with the availability flag absent or false."""
import pytest
from test_hub_page_audit import hub_app
from test_hub_presets_ui import hub
from w3c01c_lib import drive
from spoolwarden import updates

# page prelude: the state, the first-run offer and the demo switch of the Hub are simulated; the page's own controls run
ARM = """
window.mix={active:ACTIVE_VALUE, flag:FLAG_VALUE, first:true, leaves:[]};
window.__patch["GET /setup/api/state"]=window.__patch["POST /setup/api/state"]=j=>{
 const {demo_available,...rest}=j;
 return {...rest,demo:mix.active,...(mix.flag===null?{}:{demo_available:mix.flag})};
};
window.__fake["GET /setup/api/start"]=()=>({json:{show:true,done:0,total:2,hidden:false,finished:false,steps:[],
 first_run:mix.first?{options:[{id:'add',line:'Add',target:'web:add'},{id:'sample',line:'Sample'}]}:null}});
window.__fake["POST /setup/api/demo"]=c=>{
 mix.active=JSON.parse(c.body).on; mix.leaves.push(mix.active);
 return {json:{ok:true,demo:mix.active}};
};
"""
# page script: one Leave demo, then samples of the Settings button, and again after leaving and returning to Settings
CROSS = """
location.hash='#overview';
await pageUp();
await unlockWithCode();
const action=k=>$('[data-action="'+k+'"]');
const settings=async()=>{
 location.hash='#settings/general';
 await until(()=>$('.settings__group[data-id="general"]'),'General');
};
await settings();
await until(()=>action('leave-demo') && action('settings-leave-demo'),'two actions');
await sleep(350);
function sample(){
 const node=action("settings-leave-demo"),r=node?.getBoundingClientRect();
 return {active:S.demo,flag:S.demo_available??null,hasFlag:Object.hasOwn(S,'demo_available'),
    hash:location.hash,banner:!!$('.demo-bar'),leave:!!action('leave-demo'),dialog:!!$('dialog[open]'),
    button:!!node,visible:!!(r?.width && r.height && getComputedStyle(node).visibility==='visible'),
    rect:r?[r.x,r.y,r.width,r.height]:null,enabled:!!node&&!node.matches(':disabled,[aria-disabled=true]')&&!node.closest('[inert]'),
    offer:!!action('settings-try-demo')};
}
const before=sample();
const method=mix.flag===null?'leave-demo':'settings-leave-demo';
action(method).click();
const confirm=await until(()=>$('dialog[open]') && btnIn($('dialog[open]'),T('demo_leave')),'leave confirmation');
confirm.click();
await until(()=>S.demo===false && !$('dialog[open]'),'state off and dialog closed');
const start=performance.now();
await sleep(350);
const elapsed=performance.now()-start, off=sample();
location.hash='#overview';
await until(()=>$('.start:not(.start--loading) .start__title'),'overview');
await settings();
await sleep(350);
return {method,before,elapsed,off,back:sample(),leaves:mix.leaves,
 writes:window.__calls.filter(c=>c.key==="POST /setup/api/start").length};
"""

@pytest.mark.parametrize("flag",["null","false"])
def test_cross(hub,tmp_path,flag):
    result=drive(hub,tmp_path,"cross",CROSS,ARM.replace("ACTIVE_VALUE","true").replace("FLAG_VALUE",flag))
    assert result["leaves"]==[False] and not result["writes"]
    before=result["before"]
    assert all(before[k] for k in ("active","banner","leave","visible","enabled"))
    for key in ("before","off","back"):
        r=result[key]
        assert r["hash"]=="#settings/general" and not r["dialog"]
        assert r["hasFlag"]==(flag=="false") and r["flag"] is (None if flag=="null" else False)
    for key in ("back","off"):
        r=result[key]
        assert not any(r[k] for k in ("active","banner","leave","offer","visible","enabled")),r

