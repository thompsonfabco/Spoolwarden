"""Three sealed spools of one new product, as one row of three or as three rows, are one new filament in the Add receipt, with the same spools saved."""
import pytest,json,sqlite3
from contextlib import closing
from test_web_app_audit import _serving_add,_drive
from test_nested_inventory_visibility import selected_workshop
from spoolwarden.inventory.mutations import state_of

# page script: add custom rows of new filaments in the Add page, preview, add, and read the receipt
SCRIPT=r"""
const button=()=>press("New filament"),bar=()=>$(".add__bar-btn");
await until(()=>button()&&bar()&&!$('main [aria-busy="true"]:not(button)'),"Add");
const real=window.fetch.bind(window), sent=[];
window.fetch=async(u,i)=>{
 const r=await real(u,i);
 if(String(u).includes('/api/add')&&i?.body){
   const data=await r.clone().json();
   sent.push({body:JSON.parse(i.body),status:r.status,ids:data.spool_ids,items:data.items,error:data.error});
 }
 return r;
};
const field=(label,root)=>[...root.querySelectorAll('.field')].find(f=>$('.field__label',f)?.firstChild.textContent.trim()===label).querySelector('input');
function edit(el,v){el.value=v;for(const e of ['input','change'])el.dispatchEvent(new Event(e,{bubbles:true}));}
const units=[];
for(const [name,net,tare,rate,count] of INPUTS){
 button().click();
 const card=[...document.querySelectorAll('.add__card')].pop();
 for(const [label,value] of [['Brand','WeightLab'],['Name',name],['Material','PLA'],['Spools',count],['Net weight',net],['Empty spool weight',tare],['Price per kg',rate]])edit(field(label,card),String(value));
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
@pytest.mark.parametrize("counts",[(3,),(1,1,1)])
def test_rates(selected_workshop,tmp_path,monkeypatch,counts):
    rows=[("Coast",600,140,25.50,q) for q in counts]
    expanded=[row[:4] for row in rows for i in range(row[4])]
    url=selected_workshop[1]
    path=tmp_path/"inventory.sqlite"
    with closing(_serving_add(tmp_path,monkeypatch,url,False)) as running:
        web=next(running)
        out=_drive(web,tmp_path,SCRIPT.replace("INPUTS",json.dumps(rows)),1280,"light")
        print("browser",json.dumps(out),flush=True)
        pre,post=out["sent"]
        assert pre["status"]==post["status"]==200 and pre["body"]["items"]==post["body"]["items"]
        ids=post["ids"]
        assert "1 new filament needs a preset line." in out["receipt"],"guidance counts rows, not the one new product"
    values=[]
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
        for sid,row in zip(ids,expanded):
            fid,a,b=db.execute("SELECT s.filament_id,s.payload,f.payload FROM spool s JOIN filament f ON s.filament_id=f.id WHERE s.id=?",(sid,)).fetchone()
            s,f=json.loads(a),json.loads(b)
            v=[sid,fid,f["name"],f.get("weight"),f.get("spool_weight"),f.get("price"),s.get("initial_weight"),s.get("price"),state_of(s),s.get("remaining_weight")]
            print("saved",row,v,flush=True)
            values.append(v)
    assert len(ids)==len(set(ids))==len(expanded)==3
    assert len({v[1] for v in values})==1
    for v,(name,n,t,rate) in zip(values,expanded):
        assert v[2:6]==[name,n,t,round(n*rate/1000,2)]
        assert v[6]==v[9]==n and v[7] is None and v[8]=="sealed"      # initial and remaining weight read back from the saved spool
