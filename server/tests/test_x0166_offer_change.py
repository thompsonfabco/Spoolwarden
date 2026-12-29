import pytest,json
from test_hub_page_audit import hub_change,hub_app
from test_hub_device_tab import _drive,DEVICES_PRELUDE
from spoolwarden import reader_config,reader_tokens

from pathlib import Path
from cryptography.hazmat.primitives.asymmetric import ec
from spoolwarden import config
import test_hub_devices as lib

# Browser script: opens a reader detail, changes the offer, and records what the list and the dialog show
SCRIPT=DEVICES_PRELUDE+r"""
unlock();
const row=()=>$$(".coll--paired .coll__item").find(i=>text($(".devices__name",i))==="Tag Reader for Workshop X1");
await until(()=>row()&&!$("[aria-busy=true]:not(button)"),"reader row");
const visible=n=>!!n&&!!n.getClientRects().length&&getComputedStyle(n).visibility==="visible";
const controls=n=>$$("button",n).filter(visible).map(b=>[b.dataset.action,text(b)]);
out.list=row().innerText;
out.buttons=controls(row());
const get=window.fetch;
out.responses=[];
window.fetch=async(u,o)=>{
 const r=await get(u,o);
 if(r.url.endsWith("/device/reader-TID")||r.url.endsWith("/devices")){
    const d=await r.clone().json(), info=d.device||d.devices.find(x=>x.id==="reader-TID");
    out.responses.push({path:r.url.split("/api/").pop(),status:r.status,ota:d.ota_capable,offer:d.offered_build,old:info?.out_of_date,newest:info?.newest});
 }
 return r;
};
const openDetail=async()=>{
 const n=out.responses.length;
 $('[data-action="open"]',row()).click();
 await until(()=>dlg()&&$("form.group",dlg())&&out.responses.length>n,"reader detail");
};
await openDetail();
const first=dlg(),firstRow=row();
function sample(){
 const box=dlg(),ota=box&&$('[data-action="device-ota"]',box);
 return {list:row()?.innerText,sameRow:firstRow===row(),modal:!!box,sameDialog:first===box,update:visible(ota),
 enabled:visible(ota)&&!ota.matches(':disabled,[aria-disabled=true]'),advice:box?.innerText.includes("Out of date"),requests:out.responses.length};
}
out.before=sample();
out.transition=await (await fetch("/_offer_step",{method:"POST"})).json();
const t=performance.now();
await window.refresh();
out.returned=performance.now()-t;
await sleep(1800);
out.held=sample();
out.elapsed=performance.now()-t;
if(dlg()){
 $('.dialog__foot [data-action="confirm"]',dlg()).click();
 await until(closed,"closed");
}
await until(()=>row()&&!$("[aria-busy=true]:not(button)"),"list after close");
out.closed=sample();
await openDetail();
out.back=sample();
out.writes=sent.filter(([k])=>k.startsWith("device/")).map(([k])=>k);
return out;
"""

@pytest.mark.parametrize("stage",["appear","disappear"])
def test_devices(hub_change,tmp_path,monkeypatch,stage):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]/"reader/tools"))
    from ota_publish import sign_image
    tid,=[r["id"] for r in reader_tokens.readers() if r["name"]=="Tag Reader for Workshop X1"]
    build=100
    reader_tokens.record_seen([dict(id=tid,build=build,seen_at="2026-12-01T00:00:00+00:00")],now=1800000000)
    folder=config.paths().state/"reader-fw"
    folder.mkdir(exist_ok=True)
    image=b"synthetic offer only"
    meta=json.dumps(sign_image(image,ec.generate_private_key(ec.SECP256R1()),200)).encode()
    (folder/"firmware.bin").write_bytes(image)
    from test_hub_page_audit import HttpsOrigin
    from starlette.responses import JSONResponse
    manifest=folder/"manifest.json"
    if stage=="disappear": manifest.write_bytes(meta)
    original=HttpsOrigin.__call__
    async def step(self,scope,receive,send):
        if scope.get("path")=="/_offer_step":
            if stage=="appear": manifest.write_bytes(meta)
            else: manifest.rename(folder/"withdrawn.json")
            return await JSONResponse(dict(offer=reader_tokens.offered_build()))(scope,receive,send)
        return await original(self,scope,receive,send)
    monkeypatch.setattr(HttpsOrigin,"__call__",step)
    result=_drive(hub_change+"#devices",tmp_path,SCRIPT.replace("TID",tid),1280,"light")
    print(stage,json.dumps(result),flush=True)
    eligible=stage=="appear"
    assert result["before"]["update"]!=eligible and not result["writes"]
    assert result["transition"]["offer"]==(200 if eligible else None)
    assert result["back"]["update"]==result["back"]["advice"]==eligible
    assert result["held"]["update"]==result["held"]["advice"]==eligible
    assert ("Out of date" in result["held"]["list"])==eligible

