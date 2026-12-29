"""The two Enterprise overview refusals as the Hub sends them (permission, database outage) read in the selected language.
"""
import json
from pathlib import Path
import pytest
from test_hub_page_audit import hub_app
from test_hub_presets_ui import AsHttps
from test_hub_page_audit import _serve

@pytest.fixture
def hub(hub_app,lang,monkeypatch):
    monkeypatch.setenv('SPOOLWARDEN_STRINGS_DIR',str(Path(__file__).resolve().parents[2]/'strings'))
    app=AsHttps(hub_app[0])
    async def initial(scope,receive,send):
        if scope['type']=='http' and scope['path'].rstrip('/')=='/setup':
            scope=dict(scope,headers=[(k,v) for k,v in scope['headers'] if k!=b'accept-language']+[(b'accept-language',lang.encode())])
            print("initial catalogue request",lang,scope['path'])
        return await app(scope,receive,send)
    running=_serve(initial,hub_app[1])
    try:
        yield running.url + '/setup'
    finally:
        running.stop()
from test_mr_at_x0059_x0154_enterprise_error import ENTERPRISE_ON
from w2c01_lib import drive
pytestmark=pytest.mark.browser_audit  # every test here drives the page in a browser
ROOT=Path(__file__).resolve().parents[2]  # the server folder, where strings/ holds the catalogues
# page prelude: the overview read answers with the refusal once, then with success; every other request is refused
BOOT="""
const keyState="GET /setup/api/state", oldState=window.__patch[keyState];
let stateCopy;
window.__patch[keyState]=j=>{stateCopy=oldState(j);return stateCopy};
window.__fake["POST /setup/api/state"]=()=>({status:200,json:structuredClone(stateCopy)});
window.__fake["GET /setup/api/auth/factors"]=()=>({status:200,json:{factors:[],credentials:[]}});
window.reqs=[]; window.blocked=[];
const wrapped=window.fetch.bind(window);
window.fetch=function(input,init={}){
 const u=new URL(input.url||input,location.href), k=(init.method||input.method||"GET").toUpperCase()+" "+u.pathname;
 if(u.origin!==location.origin || (!k.startsWith("GET ")&&k!=="POST /setup/api/state") ||
    (u.pathname.startsWith("/setup/api/auth/")&&k!=="GET /setup/api/auth/factors") ||
    (u.pathname.startsWith("/setup/api/enterprise/")&&k!=="GET /setup/api/enterprise/overview")){
   window.blocked.push(k);return Promise.reject(new Error("outside fixture"))}
 return wrapped(input,init);
};
window.__fake["GET /setup/api/enterprise/overview"]=()=>{
 const reply=window.reqs.length?{status:200,json:{counts_locked:true}}:window.refusal;
 window.reqs.push(reply.status);return reply};
"""
# page script: open Enterprise, read the refusal text, press the retry and read the recovered overview
DRIVE="""
await pageUp();
await until(()=>document.documentElement.lang===window.want.lang && SW.t("common_try_again")===window.want.retry &&
 SW.t("enterprise_error",{reason:""}).trim()===window.want.heading,"loaded catalogue");
location.hash="#enterprise";
const panel=()=>document.querySelector('[data-section="enterprise"] .ent__panel');
const retry=()=>panel()&&Array.from(panel().querySelectorAll("button")).find(b=>b.innerText.trim()===window.want.retry && b.getClientRects().length && !b.disabled);
const button=await until(retry,"localized retry");
const before=panel().innerText;
const label=button.getAttribute("aria-label")||button.innerText.trim();
const visible=!button.closest('[hidden],[aria-hidden=true]');
const start=window.reqs.slice();
button.click();
await until(()=>panel()&&panel().querySelector(".ent__toggles"),"successful overview");
await sleep(250);
return {before,label,visible,start,lang:document.documentElement.lang,reads:window.reqs,blocked:window.blocked,
 recovered:panel().innerText.includes(SW.t("ent_overview_title")),old:panel().innerText.includes(window.want.heading)||panel().innerText.includes(window.want.received),retry:!!retry()};
"""
@pytest.mark.parametrize("lang",["en","de","ru"])
@pytest.mark.parametrize("status",[403,503])
def test_detail(hub,tmp_path,lang,status):
    cat=json.loads((ROOT/'strings'/f'{lang}.json').read_text(encoding='utf-8'))
    want=dict(lang=lang,retry=cat['common_try_again'],heading=cat['enterprise_error'].replace('{reason}','').strip())
    detail=cat["ent_perm_na_title" if status==403 else "ent_db_unavailable_banner"]
    body={"error":"insufficient permission"} if status==403 else dict(error="ent_db_unavailable",code="ent_db_unavailable",message="Enterprise database is unavailable. Sign-in and changes are paused until it returns.")
    want["received"]="Insufficient permission." if status==403 else body["message"]
    init=f'localStorage.setItem("spoolwarden.language","{lang}");document.cookie="spoolwarden_lang={lang}; path=/";window.want={json.dumps(want)};window.refusal={json.dumps(dict(status=status,json=body))};\n'
    out=drive(hub,tmp_path,f'detail_{lang}_{status}',DRIVE,init+ENTERPRISE_ON+BOOT)
    assert out["start"]==[status] and out["reads"]==[status,200] and not out["blocked"]
    assert out["recovered"] and not out["old"] and not out["retry"]
    assert out["visible"] and out["label"]==want["retry"] and out["lang"]==lang
    assert out["before"].count(want["heading"])==1
    assert out["before"].count(detail)==1 and "ent_db_unavailable" not in out["before"]



