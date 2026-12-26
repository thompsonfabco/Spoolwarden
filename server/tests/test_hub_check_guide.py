"""The guide of a failed storage locations check, on a phone-wide Overview in each language of the page."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from spoolwarden import status
from test_hub_device_warning_languages import hub  # noqa: F401
from test_hub_page_audit import hub_app  # noqa: F401
from w2c01_lib import drive

ROOT = Path(__file__).resolve().parents[2]  # the repository, for the catalogues

# the page script: opens the guide of the row and measures the page's width
DRIVE = """
location.hash="#overview";
await pageUp();
await until(()=>document.documentElement.lang===window.locale && SW.t("guide_title")===window.title,"loaded locale");
const item=()=>document.querySelector('.overview__checks [data-strip="hub.storage-locations"]')?.closest('.coll__item');
const guide=await until(()=>item()?.querySelector('.overview__guide'),"the guide");
guide.querySelector('summary').click();
const root=document.documentElement;
return {steps:[...guide.querySelectorAll('li')].map(li=>li.innerText.trim()),commands:guide.querySelectorAll('code').length,
 open:guide.open,width:innerWidth,overflow:root.scrollWidth-root.clientWidth,clipped:guide.scrollWidth-guide.clientWidth};
"""


@pytest.mark.parametrize("lang", ["en", "de", "ru"])
def test_the_storage_locations_guide_fits_a_phone(hub, tmp_path, monkeypatch, lang):  # noqa: F811
    real = status.collect
    row = status.Row(status.FAIL, "Storage locations need a look", "", group="Hub", key="hub.storage-locations")
    monkeypatch.setattr(status, "collect", lambda *args, **kwargs: [*real(*args, **kwargs), row])
    cat = json.loads((ROOT / "strings" / f"{lang}.json").read_text("utf-8"))
    init = (f'localStorage.setItem("spoolwarden.language","{lang}");document.cookie="spoolwarden_lang={lang}; path=/";'
            f'window.locale="{lang}";window.title={json.dumps(cat["guide_title"])};')
    out = drive(hub, tmp_path, f"guide_{lang}", DRIVE, init, width=390)
    assert out["open"] and out["width"] == 390, out
    assert out["steps"][0] == cat["guide_locations"] and out["commands"] == 0, out
    assert out["overflow"] <= 0 and out["clipped"] <= 0, out
