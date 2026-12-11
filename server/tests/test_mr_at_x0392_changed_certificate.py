"""MR-AT-X0392: a Label Reader certificate that changed can be trusted from the page, also when the Hub's answer carries the
change together with an error text (RTA-X0392). Real Hub page. Transport control: the answer of the reader test route (the
real one needs a TLS reader whose certificate changed) is the error answer the Hub gives for a reader that does not
answer, with the pin fields set."""
from __future__ import annotations

import pytest

from spoolwarden import config

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

@pytest.fixture
def reader_on(hub_app):  # noqa: F811
    """The Label Reader module on, so the settings group shows the reader address and its test button."""
    cfg = config.load()
    cfg["modules"]["local_intake"] = True
    config.save(cfg)


# transport controls set before the page's own scripts (what the test Hub cannot do by itself)
ARM = ('window.__fake["POST /setup/api/settings/local-intake/test"] = () => ({ status: 200, json: { ok: false, error: "the certificate is not the one saved",'
       ' pin: "changed", pinned: "aa11bb22cc33dd44", fp: "ee55ff66aa77bb88", tiers: {} } });')

# the page script: presses the page's controls and reads back what the page shows
DRIVE = """
location.hash = "#settings/label-reader";
await pageUp();
await unlockWithCode();
const addr = await until(() => $('input[name="local_intake.url"]'), "the reader address");
typeInto(addr, "https://reader.example:8443");
$('[data-action="test-reader"]').click();
await sleep(2500);
const trust = $('[data-action="trust-reader-cert"]');
return { trust: !!trust, text: $("main").textContent.includes(T("settings_reader_cert_changed")), new_fp: $("main").textContent.includes("ee55 ff66 aa77 bb88") };
"""


def test_a_changed_certificate_offers_trust_even_with_an_error_text(reader_on, hub, tmp_path):
    out = drive(hub, tmp_path, "x0392", DRIVE, ARM)
    assert out["trust"] is True, "the page showed only the error text; the changed certificate cannot be trusted"
    assert out["text"] is True and out["new_fp"] is True
