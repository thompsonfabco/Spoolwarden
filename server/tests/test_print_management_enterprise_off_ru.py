import json, subprocess
from pathlib import Path
import pytest
from test_hub_page_audit import _node, _serve, hub_app
from test_hub_presets_ui import AsHttps
import test_hub_enterprise_lock as ent
from test_enterprise_c3_fixes import enterprise_env
from test_setup_page import CODE

pytestmark=pytest.mark.browser_audit  # runs in the browser lane
ROOT=Path(__file__).resolve().parents[2]  # repository root, for the strings folder and the page driver
SCRIPT=r"""
const $=s=>document.querySelector(s), text=e=>e?.innerText?.trim();
async function wait(fn) {
 for(let i=0;i<240;i++){const v=fn();if(v)return v;await new Promise(r=>setTimeout(r,50))}
 throw Error(String(fn)+' '+document.querySelector('main')?.innerText.slice(0,320));
}
const enabled=ENABLED, link='nav a[href="#enterprise"]';
const ready=()=>document.documentElement.lang==='ru' && window.SW && document.querySelector('[data-section="enterprise"]') && !$('.chip--lock .skeleton__line') && (enabled?$('.ent__panel'):$('.empty__title'));
await wait(ready);
const data={lang:document.documentElement.lang};
function read(){
 const label=$(link+' .nav__label'), action=$('main .empty a[href="#features"]');
 return {nav:label.firstChild.textContent.trim(),suffix:label.querySelector('.sr')?.textContent||'',heading:text($('h1.page-head__title')),title:text($('main .empty__title')),body:text($('main .empty__text')),action:text(action),href:action?.getAttribute('href'),subtabs:text($('.ent__nav')),lock:SW.lock?.state};
}
if(enabled) await wait(()=>text(document.querySelector(".ent__nav")) && !document.querySelector(".ent__panel .skeleton__line") && !document.querySelector('main [aria-busy=true]:not(button)')); data.direct=read();
if(!enabled){
 SW.setLock("unlocked",{code:"CODEHERE"});
 await wait(()=>$('button.chip--lock[data-state="unlocked"]'));
 $('main .empty a[href="#features"]').click();
 const row='.coll--features [data-key="enterprise"]';
 await wait(()=>$(row+' button'));
 data.features={hash:location.hash,label:text($(row+' .coll__name')),state:$(row).dataset.state,heading:text($('h1.page-head__title'))};
 $(row+' button').click();
 data.drawer=text(await wait(()=>$('dialog[open].dialog--drawer .dialog__title')));
 (await wait(()=>$('dialog[open].dialog--drawer [data-action="cancel"]'))).click();
 await wait(()=>!$('dialog[open].dialog--drawer'));
 data.afterCancel=$(row).dataset.state;
 await wait(()=>location.hash==='#features' && !$('dialog[open]'));
 await new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)));
 data.keys=[]; try {
 for(const type of ['focusin','keydown','keyup','click']) document.addEventListener(type,e=>data.keys.push([type,e.key,e.isTrusted,e.target.tagName,e.target.getAttribute('href')]),true);
 $(link).focus();
 data.focus=document.activeElement===document.querySelector(link); if(!data.focus){data.error='no focus';return data;}
 __drive(JSON.stringify({enter:true}));
 try{ await wait(ready); }catch(e){ data.error=String(e); return data; }
 data.keyboard=read();
 $('button.chip--lock[data-state="unlocked"]').click();
 (await wait(()=>$('dialog[open] button[type="submit"]'))).click();
 await wait(()=>SW.lock.state==='locked' && ready());
 data.relocked=read(); } catch(e){data.error=String(e)} finally {data.terminal={hash:location.hash,heading:text(document.querySelector("h1.page-head__title")),focus:document.activeElement?.outerHTML.slice(0,120)};}
}
return data;
"""  # SCRIPT: page script that reads the Enterprise heading, navigation and empty state
EXTRA=r"""
    const snapshots=[];
    const sample=async()=>{
      const ax=await send('Accessibility.getFullAXTree');
      return ax.nodes.filter(n=>!n.ignored&&['link','heading'].includes(n.role.value)&&/Предприятие|Enterprise|Функции/.test(n.name?.value)).map(n=>[n.role.value,n.name.value]);
    };
    if(!r.exceptionDetails){
      snapshots.push({render:r.result.value,ax:await sample()});
      if(!r.result.value.direct.subtabs && !r.result.value.error){
        const old=(await send('Page.getFrameTree')).frameTree.frame.loaderId;
        await send('Page.reload',{ignoreCache:true});
        for(let i=0;i<300;i++){await sleep(50);if((await send('Page.getFrameTree')).frameTree.frame.loaderId!==old && (await send('Runtime.evaluate',{expression:'document.readyState'})).result.value==='complete')break;}
        const loader=(await send("Page.getFrameTree")).frameTree.frame.loaderId; snapshots[0].loaderChanged=!!loader && loader!==old; const again=await send("Runtime.evaluate",{expression:"(async()=>{"+script+"})()",awaitPromise:true,returnByValue:true},120000);
        if(again.exceptionDetails)throw Error(again.exceptionDetails.exception.description);
        snapshots.push({render:again.result.value,ax:await sample()});
      }
      r.result.value=snapshots;
    }
"""  # EXTRA: driver code that reloads the page and repeats the read in a new document
def run(tmp_path,monkeypatch,enabled,app=None):
    monkeypatch.setenv("SPOOLWARDEN_STRINGS_DIR",str(ROOT/"strings"))
    calls=[]
    def serve(asgi,port):
        async def localized(scope,receive,send):
            if scope["type"]=="http":
                headers=[(k,v) for k,v in scope["headers"] if k!=b"accept-language"]
                scope=dict(scope,headers=headers+[(b"accept-language",b"ru")])
                calls.append((scope["method"],scope["path"]))
            await asgi(scope,receive,send)
        return _serve(localized,port)
    if enabled:
        monkeypatch.setattr(ent,'_serve',serve)
        running=ent._start_enterprise_hub("non_multiuser")
    else:
        running=serve(AsHttps(app[0]),app[1])
    try:
        src=ROOT/"tests/page_drive.mjs"
        driver=tmp_path/'x0343_driver.mjs'  # outside tests/, where a stray runner fails the runner-list test
        js=src.read_text(encoding='utf-8').replace('if (o.click)',"""if(o.enter)for(const type of ['rawKeyDown','keyUp'])await send('Input.dispatchKeyEvent',{type,key:'Enter',code:'Enter',windowsVirtualKeyCode:13,nativeVirtualKeyCode:13,text:type==='keyDown'?'\\r':''});
        if (o.click)""").replace('    if (args.shot',EXTRA+'    if (args.shot')
        for sibling in ('aut5_browser_end','aut5_run', 'aut5_profile'):
            js=js.replace(f'"./{sibling}.mjs"',json.dumps((src.parent/f'{sibling}.mjs').as_uri()))
        driver.write_text(js,encoding='utf-8')
        init=tmp_path/'init.js'
        init.write_text('localStorage.setItem("spoolwarden.language","ru");',encoding='utf-8')
        script=tmp_path/'observe.js'
        script.write_text(SCRIPT.replace('ENABLED',json.dumps(enabled)).replace('CODEHERE',CODE),encoding='utf-8')
        proc=subprocess.run([_node(),str(driver),'--url',running.url+'/setup#enterprise','--script',str(script),'--init',str(init),'--width','1440','--height','1200'],capture_output=True,text=True,encoding='utf-8',timeout=300)
        assert proc.returncode==0,proc.stderr
        obs=json.loads(proc.stdout)
    finally:
        running.stop()
    reads=[p for m,p in calls if p.startswith('/setup/api/enterprise/')]
    writes=[p for m,p in calls if m!='GET' and p.startswith('/setup/api/modules')]
    print('OBS',json.dumps(dict(enabled=enabled,views=obs,enterprise=reads,writes=writes),ensure_ascii=False),flush=True)
    assert len(obs)==(1 if enabled else 2) and not writes
    assert bool(reads)==enabled
    for item in obs:
        view=item['render']
        assert view['lang']=='ru'
        assert view['direct']['heading']==view['direct']['nav']=='Предприятие'
        if enabled:
            assert not view['direct']['suffix'] and view['direct']['subtabs']
        else:
            assert view['features']==dict(hash='#features',label='Предприятие',state='off',heading='Функции')
            assert view['drawer']=='Включить «Предприятие»?' and view['afterCancel']=='off'
            assert obs[0]['loaderChanged']
            assert not view.get('error') and view['focus']
            for event in ('keydown','click'):
                assert any(t==event and trusted and href=='#enterprise' for t,key,trusted,tag,href in view['keys'])
            assert ['heading','Предприятие'] in item['ax']
            for k in ('direct','keyboard','relocked'):
                v=view[k]
                assert v['nav']==v['heading']=='Предприятие'
                assert v['title']=='Предприятие отключено'
                assert v['body']=='Включите Enterprise в разделе «Функции», чтобы управлять здесь пользователями, входом и сертификатами.'
                assert v['suffix']==', отключено' and v['action']=='Перейти в «Функции»' and v['href']=='#features'
            assert view['relocked']['lock']=='locked'
            assert ['link','Перейти в «Функции»'] in item['ax']
            assert any(r=='link' and 'Предприятие' in n and ', отключено' in n for r,n in item['ax'])

def test_enterprise_off_russian_disabled(hub_app,tmp_path,monkeypatch):
    run(tmp_path,monkeypatch,False,hub_app)

def test_enterprise_off_russian_enabled(enterprise_env,tmp_path,monkeypatch):
    run(tmp_path,monkeypatch,True)
