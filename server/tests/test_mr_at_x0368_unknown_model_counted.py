"""MR-AT-X0368: the Printers header counts a reachable printer whose model is not known ("unknown_model") as connected, as its row
does, not as offline (RTA-X0368). Real Hub page. Transport control: the states answer of the Hub has its first printer set to
"unknown_model" and the others to "offline" (the test Hub has no printer that is reachable without a model)."""
from __future__ import annotations

from spoolwarden.setup_console import summaries
from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w3c01c_lib import drive

ARM = """
window.__patch["GET /setup/api/printers/states"] = (json) => ({ ...json, printers: json.printers.map((p, i) => ({ ...p, state: i === 0 ? "unknown_model" : "offline" })) });
"""  # transport control: the first printer of the states answer is reachable with no known model, the others offline

DRIVE = """
location.hash = "#printers";
await pageUp();
await until(() => $(".printers-meta") && calls("printers/states").length, "the header and the states read");
await sleep(1000);
const configured = S.printers.list.filter((p) => p.configured).length;
return { meta: $(".printers-meta").textContent, configured };
"""  # page script: opens Printers and reads back the header counts


def test_the_header_counts_an_unknown_model_printer_as_connected(hub, tmp_path):
    out = drive(hub, tmp_path, "x0368", DRIVE, ARM)
    assert out["configured"] >= 2, out
    assert T("printers_meta_connected", count=1) in out["meta"], out
    assert T("printers_meta_offline", count=out["configured"] - 1) in out["meta"], out


OVERVIEW = """
location.hash = "#overview";
await pageUp();
await until(() => $(".tiles") && S.printers.list.length, "the tiles");
return { tiles: $(".tiles").textContent, nav: ($('a[href="#printers"] .nav__summary') || {}).textContent || "" };
"""  # OVERVIEW: page script that reads the printers tile and the Printers entry of the menu
UNKNOWN = r"""window.__patch["GET /setup/api/state"] = (j) => ({ ...j, printers: { ...j.printers, list: j.printers.list.map((p, i) => ({ ...p, state: i === 0 ? "unknown_model" : "offline" })) } });
"""  # UNKNOWN: the state answer's first printer is reachable with no known model, the others offline


def test_overview_counts_an_unknown_model_printer_as_connected(hub, tmp_path):
    out = drive(hub, tmp_path, "x0368_overview", OVERVIEW, UNKNOWN)
    assert T("overview_tile_printers_connected", count=1) in out["tiles"], out


def test_the_menu_line_counts_an_unknown_model_printer_as_connected():
    listed = [{"state": "unknown_model", "configured": True}, {"state": "connected", "configured": True},
              {"state": "offline", "configured": True}]
    assert summaries._printers({"printers": {"list": listed}}) == "2 connected · 1 offline"
