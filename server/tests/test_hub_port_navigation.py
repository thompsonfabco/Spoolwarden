"""A port change keeps being followed after the user leaves the Network group: a verified move opens the new address, a failed or unverified one is told when the group is shown again."""
import json
from pathlib import Path
import pytest
import test_hub_presets_ui
from test_hub_settings import PRELUDE,hub,hub_app,_drive


def patched_driver(source: str) -> str:
    """The page driver with a log of every request it pauses (off this origin they are answered with an empty 204 at once),
    markers the script can set, and a wait of 30 s after the last marker; the log is written next to the script as .jsonl."""
    s = source
    def insert(key,addition):
        nonlocal s
        assert s.count(key)==1
        s=s.replace(key,addition+'\n'+key)
    insert('    ws.onmessage = (m) => {',r"""
        let seq=0,mainFrame,releaseAt;
        const origin=new URL(args.url).origin;
        const log=(kind,info={})=>{
          const ms=performance.now();
          writeFileSync(args.script+".jsonl",JSON.stringify({seq:seq++,ms,kind,...info})+"\n",{flag:"a"});
          return ms;
        };""")
    insert('      if (msg.id && waiting.has(msg.id)) {',r"""
          if(msg.method==="Fetch.requestPaused"){
            const {requestId:id,resourceType:type,frameId,request}=msg.params;
            const u=new URL(request.url),outside=u.origin!==origin;
            log("paused",{id,type,main:mainFrame===frameId,method:request.method,origin:u.origin,path:u.pathname,query:!!u.search,outside});
            if(outside){
              send("Fetch.fulfillRequest",{requestId:id,responseCode:204,body:""}).then(()=>log("fulfilled",{id}))
               .catch(e=>{log("failed",{id});errors.push(e.message);});
            }else send("Fetch.continueRequest",{requestId:id}).catch(e=>errors.push(e.message));
            return;
          }""")
    insert('      if (o.click) for (const type of ["mousePressed", "mouseReleased"]) await send("Input.dispatchMouseEvent", { type, x: o.click[0], y: o.click[1], button: "left", clickCount: 1 });',r"""
          if(o.marker){
            const [phase,port]=o.marker;
            const when=log("marker",{phase,port});
            if(phase==="release-current")releaseAt=when;
          }""")
    insert('    const navigation = await send("Page.navigate", { url: args.url });',r"""
        mainFrame=(await send("Page.getFrameTree")).frameTree.frame.id;
        await send("Fetch.enable",{patterns:[{urlPattern:"*"}]});""")
    insert('    ws.close();\n    if (r.exceptionDetails)',r"""
        if(releaseAt)await sleep(Math.max(0,releaseAt+30300-performance.now()));
        const frame=(await send("Page.getFrameTree")).frameTree.frame;
        log("end",{original:frame.id===mainFrame&&new URL(frame.url).origin===origin});""")
    return s


@pytest.mark.parametrize('supersede',['verified','failed','unverified'])
def test_port_observation(hub,tmp_path,supersede,monkeypatch):
    real_driver=test_hub_presets_ui.DRIVER
    local=real_driver.with_name('port_navigation_driver.mjs')      # the driver with a request log, removed after the run
    local.write_text(patched_driver(real_driver.read_text()),encoding='utf-8')
    monkeypatch.setattr(test_hub_presets_ui,'DRIVER',local)
    from urllib.parse import urlsplit
    try:
        r=_drive(hub,tmp_path,PRELUDE+r"""
await loaded();await unlock();
const mark=(kind,p)=>__drive(JSON.stringify({marker:[kind,p]}));
const SECTION_READS=["stations/requests","webapp","trust/list","backups/list"];      // the sections' own list reads are POSTs with the code
const second=SECOND, real=window.fetch.bind(window), core=await import('/setup/setup_core.js');
const origin=location.origin, posts=[],events=[],unexpected=[],out={posts,events,unexpected};
const ids={8443:'a'.repeat(32),8444:'b'.repeat(32)};
const gates={},started={},delivered={};
const gate=p=>new Promise(r=>{gates[p]=r;});
const reply=x=>Response.json(x);
let latest=0;
window.fetch=async (u,init={})=>{
 const url=new URL(typeof u==="string"?u:u.url,location.href);
 if(url.origin!==origin){unexpected.push("off-origin fetch");throw Error("blocked");}
 const path=url.pathname.replace(/^\/setup\/api\//,""),method=init.method||u.method||"GET";
 if(path==="settings/port"&&method==="POST"){
   const {port}=JSON.parse(init.body);posts.push(port);latest=port;
   events.push(["accepted",port]);mark("accepted",port);
   return reply({ok:true,port,job:"port_change",job_id:ids[port]});
 }
 if(path==="job"){
   const id=url.searchParams.get("job_id");
   if(!id){
     events.push(["strip",latest]);
     return reply({version:core.S.version,name:"port_change",job_id:ids[latest],seen:true,running:true,lost:false,exit:null,text:"",redacted:true,progress:null,step:null,next:0});
   }
   const p=Number(Object.keys(ids).find(k=>ids[k]===id));
   if(!p){unexpected.push("wrong job");return reply({});}
   const job={name:"port_change",job_id:id,lost:false};
   if(!started[p]){
     started[p]=1;events.push(["unready",p]);mark("unready",p);
     return reply({...job,running:true,exit:null});
   }
   events.push(["waiting",p]);mark("waiting",p);await gate(p);
   const tag=second;events.push([tag,p]);mark(tag,p);delivered[p]=true;
   return reply({...job,running:false,exit:second==="failed"?1:0,ready_port:second==="verified"?p:null});
 }
 if(method!=="GET"&&path!=="state"&&!SECTION_READS.includes(path)){unexpected.push([method,path]);return Response.json({error:"blocked"},{status:409});}
 return real(u,init);
};
async function submit(p){
 $('#set-network [data-action="change-port"]').click();
 const dlg=await until(()=>$("dialog[open] [name=port]")?.closest("dialog"),"dialog");
 const input=$('[name="port"]',dlg);
 input.value=String(p);input.dispatchEvent(new Event("input",{bubbles:true}));
 $('[data-action="confirm"]',dlg).click();
 await until(()=>!dlg.open&&gates[p],"specific readiness poll "+p);
}
const capture=()=>({links:[...document.querySelectorAll('#set-network a')].filter(a=>["8443","8444"].includes(a.port)).map(a=>({href:a.href,label:a.innerText,visible:!!a.getClientRects().length})),
results:[...document.querySelectorAll('#set-network .result')].filter(x=>x.innerText.trim()).map(x=>[x.dataset.state,x.innerText.trim()])});
const network=$("#set-network");
const snap=()=>{
 const a=document.activeElement;
 return {...capture(),section:location.hash,visible:shown($("#set-network")),original:network.isConnected,
 focus:[a.tagName,a.id,a.className,a.getAttribute("data-action"),shown(a),a.closest("main")?.id],
 main:$("main")?.innerText.slice(0,85)};
};
try{
 location.hash="#settings/network";await sleep(350);
 await submit(8444);
 out.pending=snap();mark("pending",8444);
 location.hash="#devices";await until(()=>!shown($("#set-network")),"left settings");await sleep(450);
 out.away=snap();mark("away",8444);
 mark("release-current",8444);gates[8444]();
 await until(()=>delivered[8444],"current reply");
 await sleep(550);out.received=snap();mark("received",8444);
 location.hash="#settings/network";await until(()=>shown($("#set-network")),"network return");
 await sleep(500);out.back=snap();mark("back",8444);
 await sleep(1800);out.final=snap();out.same=location.origin===origin;}catch(e){out.failure=String(e).split(";")[0];}
return out;
""".replace("SECOND",json.dumps(supersede)))
    finally:
        local.unlink(missing_ok=True)
        path=tmp_path/'drive.js.jsonl'
        if path.exists():
            print(path.read_text(),flush=True)
    rows=[json.loads(x) for x in path.read_text().splitlines()]
    print(json.dumps(r),flush=True)
    assert 'failure' not in r and not r['unexpected']
    assert r['posts']==[8444]
    assert rows[-1]['kind']=='end' and all(x['seq']==i for i,x in enumerate(rows))
    assert all(a['ms']<=b['ms'] for a,b in zip(rows,rows[1:]))
    marks=[x for x in rows if x['kind']=='marker']
    assert [x['phase'] for x in marks]==['accepted','unready','waiting','pending','away','release-current',supersede,'received','back']
    assert rows[-1]['ms']-marks[5]['ms']>=30000
    assert r['same'] and rows[-1]['original']
    docs=[x for x in rows if x.get('outside')]
    src=urlsplit(hub)
    origin=f'{src.scheme}://{src.hostname}:8444'
    if supersede=='verified':
        assert len(docs)==1
        d=docs[0]
        assert marks[6]['seq']<d['seq'] and d['main'] and d['type']=='Document' and d['method']=='GET'
        assert d['origin']==origin and d['path']=='/setup' and not d['query']
        assert [x['id'] for x in rows if x['kind']=='fulfilled']==[d['id']]
    else:
        assert not docs
    assert r['away']['section']==r['received']['section']=='#devices'
    assert r['away']['focus']==r['received']['focus']
    for key in ['back','final']:
        v=r[key]
        assert v['section']=='#settings/network' and v['visible'] and v['focus'][4]
        if supersede=='unverified':
            target=origin+'/setup#settings/network'
            assert v['links']==[dict(href=target,label='Open the Hub page (Unverified) '+target,visible=True)]
            assert any(s=='warn' for s,t in v['results'])
        else:
            assert not v['links']
            if supersede=='failed':
                assert any(s=='bad' for s,t in v['results'])
