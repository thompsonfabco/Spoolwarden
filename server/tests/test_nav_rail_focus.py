"""Mounted keyboard navigation at the rail and Palette layout boundaries."""
import json
import subprocess
from pathlib import Path
import pytest
from test_hub_page_audit import hub_app, _node, _missing
from test_hub_presets_ui import hub
from test_web_app_audit import served

# Browser driver steps: walk the rail and phone tabs by keyboard, resizing, and log one measured row per step
STEPS=r"""
export default async function run(p) {
 const hub=await p.eval("location.pathname.startsWith('/setup')")
 const sel='.shell > .nav a.nav__item[href]'
 await p.waitFor('document.querySelector('+JSON.stringify(sel)+')', 'actual navigation')
 await p.eval("document.fonts.ready.then(()=>true)")
 const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms))
 const settle=async()=>{await sleep(120);await p.eval("new Promise(ok=>requestAnimationFrame(()=>requestAnimationFrame(()=>ok(true))))")}
 const start=await p.eval('location.hash')
 const current=()=>p.eval('document.activeElement?.matches('+JSON.stringify(sel)+') ? document.activeElement.hash : ""')
 const measure=async (step,expected)=>{
   const data=await p.eval('('+(()=>{
     const el=document.activeElement, n=el.closest('.shell > .nav')
     if(!n)return {miss:true,tag:el.tagName}
     const label=el.querySelector('.nav__label')
     const walker=document.createTreeWalker(label,NodeFilter.SHOW_TEXT)
     const parts=[]
     const bounds=r=>[r.left,r.top,r.right,r.bottom]
     const rect=o=>bounds(o.getBoundingClientRect())
     for(let word;word=walker.nextNode();){
       if(!word.textContent.trim() || word.parentElement.closest('.sr,[hidden]')) continue
       const range=document.createRange()
       range.selectNodeContents(word)
       if(!range.getClientRects().length||getComputedStyle(word.parentElement).clipPath!=='none')continue
       for(const r of range.getClientRects()) parts.push({word:word.textContent.trim(),bounds:bounds(r)})
     }
     const clips=[[0,0,innerWidth,innerHeight],rect(label),rect(el)]
     for(let a=label;a;a=a.parentElement){
       const s=getComputedStyle(a), b=a.getBoundingClientRect()
       if(s.overflowX==='visible'&&s.overflowY==='visible')continue
       const x=b.left+a.clientLeft, y=b.top+a.clientTop
       clips.push([s.overflowX==='visible'?0:x,s.overflowY==='visible'?0:y,
         s.overflowX==='visible'?innerWidth:x+a.clientWidth,s.overflowY==='visible'?innerHeight:y+a.clientHeight])
     }
     const inside=([l,t,r,b])=>clips.every(([x,y,w,h])=>x-1<=l&&y-1<=t&&r<=w+1&&b<=h+1)
     const e=el.getBoundingClientRect(), s=getComputedStyle(el), ns=getComputedStyle(n)
     const center=document.elementFromPoint(e.x+e.width/2,e.y+e.height/2)
     const hit=el.contains(center)
     const within=e.top>=-1&&e.bottom<=innerHeight+1&&e.left>=-1&&e.right<=innerWidth+1
     const outline=[s.outlineStyle,s.outlineWidth,s.outlineOffset,s.outlineColor]
     const bottom=Math.min(innerHeight,n.getBoundingClientRect().bottom)
     return {id:el.hash,parts,outline,within,hit,top:e.top,gap:bottom-e.bottom,
       height:e.height,font:getComputedStyle(label).fontSize,
       overflow:n.scrollWidth-n.clientWidth,hash:location.hash,
       fits:parts.length>0&&parts.every(a=>inside(a.bounds)),visible:el.matches(':focus-visible'),
       look:document.documentElement.dataset.look,position:ns.position,same:n===window.__mountedNav,
       size:[innerWidth,innerHeight],ratio:devicePixelRatio,scale:visualViewport.scale,
       available:n.clientWidth-parseFloat(ns.paddingLeft)-parseFloat(ns.paddingRight),
       scrollWidth:n.offsetWidth-n.clientWidth-parseFloat(ns.borderRightWidth)-parseFloat(ns.borderLeftWidth),
       scroll:[scrollX,scrollY,n.scrollLeft,n.scrollTop],lang:document.documentElement.lang}
   }).toString()+')()')
   if(!data.miss){
     const {root}=await p.send('DOM.getDocument')
     const {nodeId}=await p.send('DOM.querySelector',{nodeId:root.nodeId,selector:sel+'[href="'+data.id+'"]'})
     const {nodes}=await p.send('Accessibility.getPartialAXTree',{nodeId,fetchRelatives:false})
     data.role=nodes[0]?.role?.value; data.name=nodes[0]?.name?.value
   }
   p.log({step,expected,start,...data})
 }
 const key=async(k,v,shift=false)=>{
   for(const type of ['rawKeyDown','keyUp'])await p.send('Input.dispatchKeyEvent',{type,key:k,code:k,windowsVirtualKeyCode:v,modifiers:shift?8:0})
 }
 const seek=async(id,step)=>{
   for(let i=0;i<80;i++){
     if(await current()===id){await settle();await measure(step,id);return}
     await key('Tab',9)
   }
   p.log({step,miss:true,id})
 }
 const zoom= (await p.send('Page.getLayoutMetrics')).cssVisualViewport.zoom
 const requested=Number(p.arg), actual=await p.eval('devicePixelRatio')
 const native=requested===2&&Math.abs(actual-2)<.05
 p.log({step:'zoom',requested,actual,zoom,native})
 const resize=async(w,h)=>{
    const factor=requested===2&&!native?2:1
    await p.send('Emulation.setDeviceMetricsOverride',{width:Math.round(w/factor),height:Math.round(h/factor),deviceScaleFactor:factor,mobile:false})
    await settle()
 }
 if(hub){
   await p.eval("window.__mountedNav=document.querySelector('.shell > .nav'); true")
   await resize(1280,800)
   await seek('#enterprise','rail0')
   if(requested===1){
     for(const [i,[w,h]] of [[1280,900],[1280,800],[1440,900],[1280,800]].entries()){
       await resize(w,h);await measure('rail'+(i+1),'#enterprise')
     }
   }
   await resize(1280,600)
   await measure('short-resize','#enterprise')
   // Grow an earlier row without a viewport resize, preserving the active node.
   await p.eval(`window.firstLabel=document.querySelector('.shell > .nav .nav__label');
     window.extra=document.createTextNode(" LongLabel".repeat(5));firstLabel.append(extra);true`)
   await settle();await measure('grew','#enterprise')
   await p.eval("extra.remove();true")
   await settle()
   await key('Tab',9,true);await settle();await measure('short-prev','#logs')
   await key('Tab',9);await settle();await measure('short-back','#enterprise')
 }
 await p.eval("SW.setLook('palette'); true")
 await resize(1280,481*requested)
 await p.eval("window.__mountedNav=document.querySelector('.shell > .nav');true")
 const names=await p.eval('Array.from(document.querySelectorAll('+JSON.stringify(sel)+')).filter(x=>x.checkVisibility()&&x.getClientRects().length).map(x=>x.hash)')
 p.log({step:'order',names})
 for(let i=0;i<names.length;i++) {
   if(i===0)await seek(names[0],'tab0')
   else {await key('Tab',9);await settle();await measure('tab'+i,names[i])}
 }
 const chosen=hub?'#spools':'#add'
 for(let i=names.length-1;i>names.indexOf(chosen)&&i>=0;i--)await key('Tab',9,true)
 await settle()
 await measure('before-scroll',chosen)
 await key('PageDown',34);await sleep(450);await measure('sticky481',chosen)
 await resize(1280,480*requested);await measure('static480',chosen)
 await key('Tab',9);await settle();await measure('next480',names[names.indexOf(chosen)+1])
 await key('Tab',9,true);await settle();await measure('back480',chosen)
 await resize(1280,481*requested);await measure('return481',chosen)
 await resize(1280,482*requested);await measure('visible482',chosen)
 await resize(1280,480*requested)
 await p.eval("scrollBy(0,180);true");await sleep(400)
 p.log({step:'ordinary',y:await p.eval("scrollY")})
 for(const width of [600,601]){
   await resize(width*requested,700*requested)
   p.log({step:'tabs'+width,...await p.eval(`(()=>{
      const nav=document.querySelector('.shell > .nav')
      return {position:getComputedStyle(nav).position,
        more:!!nav.querySelector('.nav__more').offsetWidth,
        hidden:Array.from(nav.querySelectorAll('a.nav__item:not([data-tab])')).every(a=>!a.offsetWidth)}
   })()`)})
 }
 p.log({step:'reads',enterprise:await p.eval("performance.getEntriesByType('resource').filter(r=>r.name.includes('/api/enterprise')).length")})
}
"""

@pytest.mark.browser_audit
def test_hub_nav(hub,tmp_path):
    check_nav("Hub",hub,"spools",tmp_path)

@pytest.mark.browser_audit
@pytest.mark.parametrize("served",["waiting"],indirect=True)
def test_web_nav(served,tmp_path):
    check_nav("Web",served,"add",tmp_path)

def check_nav(app,url,section,tmp_path):
    src=Path(__file__).resolve().parents[2]/"tests"
    drive=(src/"hub_drive.mjs").read_text(encoding="utf8").replace('from "./','from "'+src.as_uri()+'/')
    drive=drive.replace('const api = {','const api = { send,')
    drive=drive.replace('const proc = spawn(exe,',r"""
    if(args.arg==='2'){
      mkdirSync(join(profile,'Default'),{recursive:true})
      writeFileSync(join(profile,'Default','Preferences'),JSON.stringify({partition:{default_zoom_level:{x:Math.log(2)/Math.log(1.2)}}}))
    }
    const proc = spawn(exe,""")
    drive=drive.replace('"--no-sandbox", ', '')
    assert '--no-sandbox' not in drive
    node = _node()
    if not node:
        _missing("Node 22 required")
    driver=tmp_path/'nav.mjs'
    driver.write_text(drive,encoding='utf8')
    steps=tmp_path/'steps.mjs'
    steps.write_text(STEPS,encoding='utf8')
    failures=[]
    assert url
    for zoom in (1,2):
        r=subprocess.run([node,str(driver),'--url',url,'--steps',str(steps),'--width','1280','--height','800','--hash','#'+section,'--arg',str(zoom)],capture_output=True,text=True,timeout=300)
        if r.returncode == 3:
            _missing("Chrome, Chromium or Edge required")
        if r.returncode:
            print(r.stdout,r.stderr,flush=True)
            failures.append([app,zoom,r.stdout[-600:],r.stderr[-600:]])
            continue
        rows = {row["step"]: row for row in json.loads(r.stdout)["log"]}
        for step, row in rows.items():
            print("NAV", app, zoom, json.dumps(row, ensure_ascii=False), flush=True)
            if row.get("miss"):
                failures.append((app, zoom, step, "missing"))
            elif "id" in row:
                for key in ("within", "hit", "visible", "fits", "same", "name"):
                    if not row.get(key):
                        failures.append((app, zoom, step, key))
                if (row["id"] != row["expected"] or row["role"] != "link"
                        or row["hash"] != row["start"] or row["outline"][0] == "none"
                        or row["scroll"][0] or row["scroll"][2] or row["overflow"] > 1):
                    failures.append((app, zoom, step, "navigation"))
                if row["id"] == "#enterprise" and (
                        row["name"] != "Enterprise , switched off"
                        or row["height"] < 44
                        # Console sets the label in fs-xs, Palette in fs-m: the font only has to match within Console
                        or (not step.startswith("tab") and row["font"] != rows["rail0"]["font"])):
                    failures.append((app, zoom, step, "rail label"))
        if app == "Hub" and abs(rows["short-resize"].get("gap", 99)) > 1:
            failures.append((app, zoom, "rail reveal distance"))
        if (rows["sticky481"]["position"] != "sticky" or rows["sticky481"]["scroll"][1] < 100
                or rows["static480"]["position"] != "static" or abs(rows["static480"]["top"]) > 1
                or rows["return481"]["scroll"] != rows["visible482"]["scroll"]
                or rows["ordinary"]["y"] < 170 or rows["reads"]["enterprise"]):
            failures.append((app, zoom, "scroll or activation"))
        if (rows["tabs600"]["position"] != "fixed" or not rows["tabs600"]["more"]
                or not rows["tabs600"]["hidden"] or rows["tabs601"]["position"] != "sticky"
                or rows["tabs601"]["more"]):
            failures.append((app, zoom, "phone tabs"))
    assert not failures, failures


# Browser driver steps, one look: the focused item follows reflow, but stays away once a person scrolled it away
FOLLOW_STEPS = r"""
export default async function run(page) {
  const { look, width } = JSON.parse(page.arg), item = ".shell > .nav .nav__group .nav__item";
  const settle = () => page.eval("new Promise((ok) => setTimeout(() => requestAnimationFrame(() => requestAnimationFrame(() => ok(true))), 150))");
  const resize = async (height) => { await page.send("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: 1, mobile: false }); await settle(); };
  const tab = async (back) => { for (const type of ["rawKeyDown", "keyUp"]) await page.send("Input.dispatchKeyEvent", { type, key: "Tab", code: "Tab", windowsVirtualKeyCode: 9, modifiers: back ? 8 : 0 }); await settle(); };
  const log = async (step) => page.log({ step, ...await page.eval(`(() => {
    const el = document.activeElement, nav = document.querySelector(".shell > .nav"), box = el.getBoundingClientRect(), clip = nav.getBoundingClientRect();
    const own = getComputedStyle(nav).overflowY === "auto", top = own ? Math.max(0, clip.top) : 0, bottom = own ? Math.min(innerHeight, clip.bottom) : innerHeight;
    return { id: el.hash, keyboard: el.matches(".nav__item:focus-visible"), above: Math.round(top - box.top), below: Math.round(box.bottom - bottom), own };
  })()`) });
  // an earlier group changes its height, as it does when a label changes
  const grow = async (on) => {
    await page.eval(on ? `document.querySelector("${item} .nav__label").append(window.extra = document.createTextNode(" Longer label".repeat(12))); true` : "extra.remove(); true");
    await settle();
  };
  await page.waitFor(`document.querySelector("${item}")`, "the navigation");
  await page.eval(`SW.setLook("${look}"); document.querySelector("main").style.minHeight = "3000px"; document.querySelector('${item}[href="#logs"]').focus(); true`);
  await resize(1000);
  await tab(); await log("focused");
  await resize(360); await log("smaller window");
  await grow(true); await log("grown group");
  await grow(false);
  // a person turns the wheel over the navigation, or over the page where the navigation has no scrolling of its own
  const own = await page.eval(`getComputedStyle(document.querySelector(".shell > .nav")).overflowY === "auto"`);
  await page.send("Input.dispatchMouseEvent", { type: "mouseWheel", x: 30, y: 200, deltaX: 0, deltaY: own ? -3000 : 900 });
  await settle(); await settle(); await log("scrolled away");
  await grow(true); await log("away, grown group");
  await resize(340); await log("away, smaller window");
  await grow(false);
  // the window grows until the item shows again, without a scroll: the next smaller window keeps it in view
  await resize(1000); await log("shown again");
  await resize(360); await log("shown again, smaller window");
  await tab(true); await log("next focus");
  await resize(300); await log("next focus, smaller window");
}
"""


@pytest.mark.browser_audit
@pytest.mark.parametrize("look, width", [("console", 1280), ("workbench", 1280), ("workbench", 700), ("palette", 1280), ("panes", 1280), ("panes", 700)])
def test_the_focused_item_stays_in_view_in_every_look(hub, tmp_path, look, width):
    node = _node()
    if not node:
        _missing("Node 22 required")
    tests = Path(__file__).resolve().parents[2] / "tests"
    driver, steps = tmp_path / "follow.mjs", tmp_path / "steps.mjs"
    source = (tests / "hub_drive.mjs").read_text(encoding="utf-8").replace('from "./', 'from "' + tests.as_uri() + "/")
    driver.write_text(source.replace("const api = {", "const api = { send,"), encoding="utf-8")
    steps.write_text(FOLLOW_STEPS, encoding="utf-8")
    run = subprocess.run([node, str(driver), "--url", hub, "--steps", str(steps), "--arg", json.dumps({"look": look, "width": width})],
                         capture_output=True, encoding="utf-8", timeout=300)
    if run.returncode == 3:
        _missing("Chrome, Chromium or Edge required")
    assert run.returncode == 0, run.stdout[-1500:] + run.stderr[-600:]
    rows = json.loads(run.stdout)["log"]
    print("FOLLOW", look, width, json.dumps(rows))
    assert len(rows) == 10 and all(row["keyboard"] for row in rows), rows
    assert {row["id"] for row in rows[:8]} == {"#enterprise"} and rows[8]["id"] == rows[9]["id"] == "#logs", rows
    wrong = [row["step"] for row in rows if (max(row["above"], row["below"]) > 1) != ("away" in row["step"])]
    assert not wrong, rows
