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
