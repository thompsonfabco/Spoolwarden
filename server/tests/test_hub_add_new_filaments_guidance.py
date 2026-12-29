"""The Add receipt counts the new products that need a preset line, not the rows: two new products over four rows say two."""
import pytest,json,sqlite3
from contextlib import closing
from test_web_app_audit import _serving_add,_drive
from test_nested_inventory_visibility import selected_workshop

# page script: add custom rows of new filaments in the Add page, preview, add, and read the receipt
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
edit($(".add__search input"),"PolyTerra");
const row=await until(()=>[...document.querySelectorAll(".add__row")].find(x=>text(x).includes("PolyTerra PLA Charcoal Black")&&text(x).includes("Polymaker")),"known product");
if(text($(".add__row-id",row)).replace(/\D/g,"")!=="EXPECTED")throw Error("picker identity "+text(row));
row.click();
await until(()=>$(".add__card"),"known card");
const units=[];
for(const vendor of ["BayLab","ReefLab","BayLab"]){const name="TwinCoral",net=600,tare=140,rate=25,count=1;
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
return {units,sent,preview,confirmation,receipt:$('.add').innerText};
"""

@pytest.mark.parametrize("selected_workshop",["native"],indirect=True)
def test_guidance(selected_workshop,tmp_path,monkeypatch):
    path=tmp_path/"inventory.sqlite"
    url=selected_workshop[1]
    with closing(_serving_add(tmp_path,monkeypatch,url,False)) as running:
        web=next(running)
        def products():
            with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
                return db.execute("""SELECT f.id,v.id,json_extract(v.payload,'$.name'),json_extract(f.payload,'$.name') FROM filament f JOIN vendor v ON f.vendor_id=v.id ORDER BY f.id""").fetchall()
        before=products()
        fid,=[x[0] for x in before if x[2:]==("Polymaker","PolyTerra PLA Charcoal Black")]
        out=_drive(web,tmp_path,SCRIPT.replace("EXPECTED",str(fid)),1280,"light")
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
    assert len(ids)==len(set(ids))==4 and len(created)==2
    assert {x[2:] for x in created}=={("BayLab","TwinCoral"),("ReefLab","TwinCoral")}
    by_brand={x[2]:x[0] for x in created}
    assert [x[1] for x in links]==[fid,by_brand["BayLab"],by_brand["ReefLab"],by_brand["BayLab"]]
    assert out["confirmation"]=="Add 4 spools" and "Added 4 spools: "+", ".join(map(str,ids))+"." in out["receipt"]
    assert out["receipt"].count("(new filament)")==2
    assert "2 new filaments need a preset line." in out["receipt"],"preset guidance disagrees with unique created filament IDs"
