"""What the setup page shows while the database is away."""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest
from test_hub_page_audit import hub_app  # noqa: F401  fixture the hub fixture depends on
from test_hub_presets_ui import T, _drive, hub  # noqa: F401
from w2c01_lib import drive

from spoolwarden.setup_page.shell_html import come_back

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


DENIED = r"""
await sleep(1500);
return {main:document.querySelector("main").innerText,top:document.body.innerText,wanted:T("hub_admin_ip_denied"),
  chip:T("topbar_hub_unreachable"),could:T("overview_error",{reason:""})};
"""  # DENIED: page script that reads what an administrator off the allow-list is told
OFF_LIST = r"""window.__fake["GET /setup/api/state"]=()=>({status:403,json:{error:"admin_ip_denied"}});"""  # OFF_LIST: the refusal


def test_an_administrator_off_the_allow_list_is_told_about_the_list(hub, tmp_path):
    result = drive(hub, tmp_path, "off_list", DENIED, OFF_LIST)
    assert result["wanted"].replace("`", "").split(":")[0] in result["main"], result
    assert "clear-allowlist" in result["main"] and "dmin_ip_denied" not in result["top"]
    assert "`" not in result["main"], result["main"]    # the sentence is shown as written: no command markers
    assert result["wanted"].endswith("clear-allowlist"), result["wanted"]    # no full stop to copy with the command
    assert result["chip"] not in result["top"], result


class _Away(BaseHTTPRequestHandler):
    """A page that holds the outage page in a frame and counts how often the frame asks for it."""
    asked: list[str] = []  # the addresses asked for under /away

    def do_GET(self):
        if self.path.startswith("/away"):
            self.asked.append(self.path)
            body = come_back(urlsplit(self.path).query).replace("content='15;", "content='1;") + "<p>away</p>"
        else:
            body = "<!doctype html><title>t</title><iframe src='/away?next=a%26b#enterprise'></iframe>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass


def test_the_outage_page_asks_again_at_an_address_with_a_part_after_the_hash(tmp_path):
    _Away.asked = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Away)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        _drive(f"http://127.0.0.1:{server.server_port}/", tmp_path, "await new Promise(r=>setTimeout(r,5000)); return {};")
    finally:
        server.shutdown()
        server.server_close()
    assert len(_Away.asked) >= 3 and set(_Away.asked) == {"/away?next=a%26b"}, _Away.asked
