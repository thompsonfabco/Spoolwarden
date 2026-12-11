"""MR-AT w3 group B: the Hub page names an icon, so the browser does not ask the Hub for /favicon.ico (RTA-X0238). The page's HTML
is read from the test Hub; a browser's own request for /favicon.ico is not watched here."""
from __future__ import annotations

import urllib.request

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401


def test_the_page_names_an_icon(hub):
    html = urllib.request.urlopen(hub, timeout=30).read().decode("utf-8")      # the page's own address
    assert "rel=icon" in html, "the page has no icon link, so the browser asks for /favicon.ico"
