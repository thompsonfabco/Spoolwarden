"""The demo offers and Leave buttons across Getting started, Overview and Settings before and after Leave demo, and the visible Updates summary in the Panes look."""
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
# page script: every demo button seen on First Run, Settings and Overview before and after Leave demo
DEMO = """
location.hash='#overview';
await pageUp();
await unlockWithCode();
const out=[];
const action=k=>$('[data-action="'+k+'"]');
async function snap(where){
 await sleep(350);
 // under load a button can be drawn later than that: wait for the ones this state offers, the list below is still checked whole
 const want=S.demo?['leave-demo',...(where==='settings'?['settings-leave-demo']:[])]
  :S.demo_available===true?[{first:'first-run-sample',overview:'start-demo',settings:'settings-try-demo'}[where]]:[];
 await until(()=>want.every(k=>action(k)?.getClientRects().length),'demo buttons on '+where);
 const seen=['leave-demo','settings-leave-demo','first-run-sample','start-demo','settings-try-demo'].filter(k=>action(k)?.getClientRects().length);
 out.push({where,active:S.demo,flag:S.demo_available??null,seen});
}
async function settings(){
 location.hash='#settings/general';
 await until(()=>$('.settings__group[data-id="general"]'),'general');
 await snap('settings');
}
async function overview(first){
 mix.first=first;
 location.hash='#overview';
 await until(()=>$('.start:not(.start--loading) .start__title') && (!!action('first-run-add')===first),'overview '+first);
 await snap(first?'first':'overview');
}
async function tour(){
 await overview(true); await settings(); await overview(false);
}
await tour();
if(mix.active){
 await settings();
 const leave=mix.flag===null ? action('settings-leave-demo') : action('leave-demo');
 if(!leave)return {out,leaves:mix.leaves};
 leave.click();
 const confirm=await until(()=>btnIn($('dialog[open]')||document,T('demo_leave')) && $('dialog[open]') && btnIn($('dialog[open]'),T('demo_leave')),'leave confirmation');
 confirm.click();
 await until(()=>!S.demo && !$('dialog[open]'),'demo off');
 await snap('settings');
 await tour();
}
const starts=window.__calls.filter(c=>c.key.endsWith(" /setup/api/start")).map(c=>c.key.split(" ")[0]);
return {out,leaves:mix.leaves,starts};
"""

@pytest.mark.parametrize("flag",["null","false"])
def test_demo(hub,tmp_path,flag):
    def read(active,available):
        arm=ARM.replace("ACTIVE_VALUE",active).replace("FLAG_VALUE",available)
        return drive(hub,tmp_path,"demo"+active,DEMO,arm)
    session=read("true",flag)
    reopened=read("false","true")
    for run in (session,reopened):
        assert run["starts"] and set(run["starts"])=={"GET"}
    assert session["leaves"]==[False] and not reopened["leaves"]
    assert len(session["out"])==8 and len(reopened["out"])==3
    for i,row in enumerate(session["out"]):
        assert row["active"] is (i<4) and row["flag"] is (None if flag=="null" else False)
        assert row["seen"]==((["leave-demo"]+(["settings-leave-demo"] if row["where"]=="settings" else [])) if i<4 else [])
    for row in reopened["out"]:
        assert row["active"] is False and row["flag"] is True
        assert row["seen"]==[{"first":"first-run-sample","overview":"start-demo","settings":"settings-try-demo"}[row["where"]]]

# page script: the Updates summary in the visible navigation of the Panes look on three visits
NAV = """
location.hash='#overview';
await pageUp();
await unlockWithCode();
const nav=()=>$$('a[href="#updates"] .nav__summary').find(e=>e.closest('.shell') && !e.closest('.nav--sheet') && e.getClientRects().length);
await until(()=>nav()?.textContent && S.summaries?.updates,'updates summary');
const rows=[];
for(const tab of ['updates','overview','updates']){
 $('a.nav__item[href="#'+tab+'"]').click();
 await until(()=>location.hash==='#'+tab && (tab==='overview'?$('.start,.start__hidden'):$('.updates__cards .kv')),tab);
 await sleep(200);
 const node=await until(nav,'visible shell summary');
 node.scrollIntoView({block:'nearest',behavior:'instant'});
 const r=node.getBoundingClientRect(),style=getComputedStyle(node);
 const visible=document.documentElement.dataset.look==='panes' && style.visibility==='visible' && r.width>0 && r.height>0 && r.bottom>0 && r.right>0 && r.top<innerHeight && r.left<innerWidth;
 rows.push([tab,node.innerText.trim(),S.summaries.updates,visible,[r.x,r.y,r.width,r.height]]);
}
return rows;
"""

def test_updates(hub,tmp_path,monkeypatch):
    root=tmp_path/"saved-results"
    root.mkdir()
    monkeypatch.setattr(updates,"store",lambda:root)
    monkeypatch.setattr(updates,"current_version",lambda:"0.8.2")
    monkeypatch.setattr(updates,"on_nightly",lambda:False)
    checks=[]
    for i,version in enumerate(["0.8.4",None,"0.8.2","0.8.5"]):
        if version:
            updates._write_state(latest={"version":version,"at":1794700800+i,"notes":"","going_back":""})
        else:
            for filename in ("state.xml","state.json"):
                p=root/filename
                assert p.is_file()
                p.write_text("unreadable{")
        state=updates.summary()
        print("SAVED",i,state,flush=True)
        actual=drive(hub,tmp_path,"updates"+str(i),NAV,'localStorage.setItem("spoolwarden.look","panes");')
        expected=["0.8.4 is available","0.8.2 · not checked yet","0.8.2 · up to date","0.8.5 is available"][i]
        checks.append((state["latest"]==version,all(row[1:4]==[expected,expected,True] for row in actual)))
    assert checks==[(True,True)]*4




