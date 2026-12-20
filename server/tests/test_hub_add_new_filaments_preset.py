"""One new uncovered product used by two rows adds one filament to the uncovered presets and says one; an assigned product adds none."""
from spoolwarden.profiles import lines
import pytest,json,sqlite3
from contextlib import closing
from test_web_app_audit import _serving_add,_drive
from test_nested_inventory_visibility import selected_workshop

# page script: add custom rows of new filaments in the Add page, preview, add, and read the receipt and the presets status
SCRIPT=r"""
const button=()=>press("New filament"),bar=()=>$(".add__bar-btn");
await until(()=>button()&&bar()&&!$('main [aria-busy="true"]:not(button)'),"Add");
const real=window.fetch.bind(window), sent=[];
window.fetch=async(u,i)=>{
 const r=await real(u,i);
 if(String(u).includes('/api/add')&&i?.body){
   const data=await r.clone().json();
   sent.push({body:JSON.parse(i.body),status:r.status,output:data.output,ids:data.spool_ids,items:data.items,error:data.error});
 }
 return r;
};
const field=(label,root)=>[...root.querySelectorAll('.field')].find(f=>$('.field__label',f)?.firstChild.textContent.trim()===label).querySelector('input');
function edit(el,v){el.value=v;for(const e of ['input','change'])el.dispatchEvent(new Event(e,{bubbles:true}));}
async function readStatus(){
 const r=await real("/intake/api/presets");
 const j=await r.json();
 return {status:r.status,ids:j.uncovered_filaments?.map(x=>x.id),lines:j.lines,note:j.note,error:j.error};
}
const prior=await readStatus();
edit($(".add__search input"),"PolyTerra");
const row=await until(()=>[...document.querySelectorAll(".add__row")].find(x=>text(x).includes("PolyTerra PLA Charcoal Black")&&text(x).includes("Polymaker")),"known product");
if(text($(".add__row-id",row)).replace(/\D/g,"")!=="EXPECTED")throw Error("picker identity "+text(row));
row.click();
await until(()=>$(".add__card"),"known card");
const units=[];
for(const vendor of VENDORS){const name="TwinCoral",net=600,tare=140,rate=25,count=1;
 button().click();
 const card=[...document.querySelectorAll('.add__card')].pop();
 for(const [label,value] of [['Brand',vendor],['Name',name],['Material','PLA'],['Spools',count],['Net weight',net],['Empty spool weight',tare],['Price per kg',rate]])edit(field(label,card),String(value));
 const sw=$('input[type=checkbox],input[role=switch]',card);
 if(!sw.checked)sw.click();
 units.push(['Net weight','Empty spool weight','Price per kg'].map(label=>field(label,card).closest('.field').innerText));
}
await until(()=>!bar().hasAttribute("aria-disabled"),"valid draft "+text($('.add__bar-text')));
bar().click();
await until(()=>sent.length===1&&!bar().hasAttribute("aria-disabled"),"preview");
const preview=$('.add').innerText,confirmation=text(bar());
if(sent[0].status===200&&confirmation!=="Preview"){
 bar().click();
 await until(()=>sent.length===2,"commit");
 await sleep(550);
}
return {prior,after:await readStatus(),units,sent,preview,confirmation,receipt:$('.add').innerText};
"""

@pytest.mark.parametrize("selected_workshop",["native"],indirect=True)
@pytest.mark.parametrize("assigned",[False,True],ids=["uncovered","assigned"])
def test_guidance(selected_workshop,tmp_path,monkeypatch,assigned):
    path=tmp_path/"inventory.sqlite"
    url=selected_workshop[1]
    with closing(_serving_add(tmp_path,monkeypatch,url,False)) as running:
        web=next(running)
        def products():
            with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
                return db.execute("""SELECT f.id,v.id,json_extract(v.payload,'$.name'),json_extract(f.payload,'$.name') FROM filament f JOIN vendor v ON f.vendor_id=v.id ORDER BY f.id""").fetchall()
        before=products()
        fid,=[x[0] for x in before if x[2:]==("Polymaker","PolyTerra PLA Charcoal Black")]
        if assigned:
            fixture=lines.Line("fixture","Polymaker","PolyTerra PLA","PLA",None,"none","fixture","2026-01-01",[fid])
            monkeypatch.setattr(lines,"load",lambda:lines.LineSet({"fixture":fixture}))
        def memberships():
            return {k:v.filaments for k,v in lines.load().items() if v.filaments}      # lines with members only: empty definitions come and go
        before_lines=memberships()
        script=SCRIPT.replace("EXPECTED",str(fid)).replace("VENDORS",json.dumps([] if assigned else ["BayLab","BayLab"]))
        out=_drive(web,tmp_path,script,1280,"light")
        final=memberships()
        print("browser",json.dumps(out),flush=True)
        pre,post=out["sent"]
        ids=post["ids"]
    after=products()
    created=[x for x in after if x[0] not in {v[0] for v in before}]
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
        links=[db.execute("SELECT id,filament_id FROM spool WHERE id=?",(sid,)).fetchone() for sid in ids]
    flags=[[x["filament"] for x in r["items"]] for r in (pre,post)]
    print("known",fid,"created",created,"links",links,"flags",flags,flush=True)
    assert pre["status"]==post["status"]==200 and pre["body"]["items"]==post["body"]["items"]
    prior_ids,final_ids=sorted(out["prior"]["ids"]),sorted(out["after"]["ids"])
    assert before_lines==final and (fid in prior_ids)!=assigned
    assert set(final_ids)-set(prior_ids)=={x[0] for x in created}
    assert set(prior_ids)<=set(final_ids)
    if assigned:
        assert not created and links==[(ids[0],fid)] and fid in final["fixture"]
        assert "need a preset line" not in out["receipt"] and "needs a preset line" not in out["receipt"]
    else:
        assert len(created)==1 and [x[1] for x in links]==[fid,created[0][0],created[0][0]]
        assert "1 new filament needs a preset line." in out["receipt"],"guidance counts rows, not the one new product"

