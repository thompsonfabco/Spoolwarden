"""MR-AT w3 group B: the Hub page names an icon, so the browser does not ask the Hub for /favicon.ico (RTA-X0238). Rework 1: the
icon is a same-origin file (web-shared/icon.svg, served at /setup/shared/icon.svg), not a data: URI, which the page's own content
security policy (img-src 'self' blob:) refuses. The browser case loads the page's icon address as an image under the page's real
policy and records any policy violation. Real Hub page, no test control."""
from __future__ import annotations

import urllib.request

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from w2c01_lib import drive

# the page script: the icon link's address, and whether that address loads as an image under the page's policy
ICON_DRIVE = """
const seen = [];
document.addEventListener("securitypolicyviolation", (e) => seen.push(e.violatedDirective + " " + e.blockedURI));
await pageUp();
const link = $("link[rel=icon]");
const href = link ? link.href : null;
const loaded = href ? await new Promise((done) => { const img = new Image(); img.onload = () => done(img.naturalWidth > 0); img.onerror = () => done(false); img.src = href; }) : false;
await sleep(300);
return { href, origin: location.origin, loaded, violations: seen };
"""


def test_the_page_names_an_icon(hub):
    html = urllib.request.urlopen(hub, timeout=30).read().decode("utf-8")      # the page's own address
    assert "rel=icon href='/setup/shared/icon.svg'" in html, "the page has no same-origin icon link, so the browser asks for /favicon.ico"


def test_the_icon_is_served_as_an_svg(hub):
    base = hub.split("/setup")[0]      # the test Hub's origin
    with urllib.request.urlopen(base + "/setup/shared/icon.svg", timeout=30) as r:
        assert r.status == 200 and r.headers["Content-Type"].startswith("image/svg+xml")
        assert b"<svg" in r.read()


def test_the_page_policy_lets_the_icon_load(hub, tmp_path):
    out = drive(hub, tmp_path, "w3b_icon", ICON_DRIVE)
    assert out["href"] and out["href"].startswith(out["origin"] + "/"), out
    assert out["loaded"] is True, "the icon did not load under the page's content security policy"
    assert out["violations"] == [], out["violations"]
