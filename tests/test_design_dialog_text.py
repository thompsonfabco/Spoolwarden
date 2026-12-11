"""Two dialogs that show what a person typed or picked: the dialog text wraps an unbroken long name, and the bulk review
dialog lays its rows out (a list with no bullets, the row's buttons apart, the spool's name beside its number). Source
checks; the pixels need a browser (the page audit)."""
import re

from test_design_sources import ROOT

SHARED_CSS = ROOT / "web-shared" / "components.css"     # the dialog text rule
BULK_JS = ROOT / "server" / "spoolwarden" / "setup_static" / "setup_inventory_bulk.js"     # the bulk review dialog
SPOOLS_JS = ROOT / "server" / "spoolwarden" / "setup_static" / "setup_spools.js"     # the Spools page script
SPOOLS_CSS = ROOT / "server" / "spoolwarden" / "setup_static" / "setup_spools.css"     # the Spools page styles (the bulk dialog rows)


def _rules(css: str, declaration: str) -> list[list[str]]:
    """The selector lists of every rule whose body holds `declaration`."""
    return [[s.strip() for s in m.group(1).split(",")] for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", css) if declaration in m.group(2)]


def test_the_dialog_text_wraps_an_unbroken_long_name():
    """RTA-X0347: the text of "Mark spool N empty?" carries the spool's name and had only min-width:0."""
    wrapping = [sel for sels in _rules(SHARED_CSS.read_text(encoding="utf-8"), "overflow-wrap:anywhere") for sel in sels]
    assert ".dialog__text" in wrapping, wrapping


def test_the_wrap_check_reads_a_plant():
    assert _rules(".a,.b{overflow-wrap:anywhere}.c{min-width:0}", "overflow-wrap:anywhere") == [[".a", ".b"]]


def test_the_bulk_review_rows_are_a_styled_list_with_the_name_and_apart_buttons():
    """RTA-X0349: bare <ul>/<li> with the default bullets, Preview and Confirm touching, and only '#N' per row."""
    js, css = BULK_JS.read_text(encoding="utf-8"), SPOOLS_CSS.read_text(encoding="utf-8")
    assert 'h("ul", { class: "bulk" })' in js and 'h("li", { class: "bulk__row" }' in js and 'class: "bulk__actions"' in js
    for cls in ("bulk", "bulk__row", "bulk__actions"):
        assert re.search(rf"\.{cls}\s*[,{{]", css), cls
    assert re.search(r"\.bulk\s*\{[^}]*list-style:\s*none", css)
    assert re.search(r"\.bulk__actions\s*\{[^}]*gap:", css)
    assert "names" in js and "names.get(row.id)" in js          # the row names its spool
    assert "openInventoryBulk(e.currentTarget, [...chosen], st.listAuthority, reload, " in SPOOLS_JS.read_text(encoding="utf-8")
