"""What the setup page shows while the database is away."""
import pytest
from test_hub_page_audit import hub_app  # noqa: F401  fixture the hub fixture depends on
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

pytestmark = pytest.mark.browser_audit  # runs in the browser lane

SAID = r"""
await pageUp();
const core=await import("/setup/setup_core.js");
const en=T("ent_db_unavailable_banner");
const message=en+" Emergency access requires a root terminal on the Hub. At its keyboard or over SSH, run sudo x.";
const english=core.dbAwayText(message);
window.SW_TEXT={...(window.SW_TEXT||{}),ent_db_unavailable_banner:"AWAY",ent_db_recovery_hint:"HINT"};
return {en,english,other:core.dbAwayText(message),plain:core.dbAwayText("Rights are missing.")};
"""  # SAID: page script that translates the server's outage message


def test_the_outage_message_is_said_once_and_in_the_pages_language(hub, tmp_path):
    result = drive(hub, tmp_path, "outage_words", SAID)
    assert result["english"].count(result["en"]) == 1 and result["english"].count("root terminal") == 1
    assert result["other"] == "AWAY HINT" and result["plain"] == "Rights are missing."


BOXES = r"""
await pageUp();
const regions=await import("/setup/setup_regions.js");
const failed=(status,data)=>Object.assign(new Error("no"),{status,data});
const out=document.body.appendChild(document.createElement("div"));
regions.readFailed(out,"enterprise_error",failed(401,{error:"login_required",login_required:true}),()=>{});
const signin=[...out.querySelectorAll("button")].map(b=>b.textContent);
let again=0;
const away=document.body.appendChild(document.createElement("div"));
regions.readFailed(away,"enterprise_error",failed(503,{code:"ent_db_unavailable",message:"Down."}),()=>{again++;});
await new Promise(done=>setTimeout(done,11000));
return {signin,again,wanted:T("ent_signin_title")};
"""  # BOXES: page script that shows the box of a signed-out read and of a read during an outage


def test_an_open_page_offers_sign_in_and_reads_again_after_an_outage(hub, tmp_path):
    result = drive(hub, tmp_path, "outage_boxes", BOXES)
    assert result["wanted"] in result["signin"] and result["again"] == 1


REPORTED = r"""
await pageUp();
await unlockWithCode();
location.hash="#presets";
const head=await until(()=>$(".page-head__meta")?.innerText.includes("Shed PC")&&$(".page-head__meta"),"the PC in the head");
const times=document.querySelectorAll('time[datetime="2026-12-01T10:00:00Z"]').length;
return {head:head.innerText,times};
"""  # REPORTED: page script that reads who reported in on the Slicer presets section
WHO = r"""window.__patch["GET /setup/api/presets"]=j=>({...j,pc:{name:"Shed PC",last_upload:"2026-12-01T10:00:00Z"}});"""  # WHO: the PC


def test_slicer_presets_shows_the_pcs_name_and_time(hub, tmp_path):
    result = drive(hub, tmp_path, "presets_who", REPORTED, WHO)
    assert "Shed PC" in result["head"] and result["times"] == 2
