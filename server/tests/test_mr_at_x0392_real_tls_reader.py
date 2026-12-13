"""MR-AT-X0392: a Label Reader certificate that changed can be trusted from the page, against a real HTTPS reader (RTA-X0392).
Real Hub page and routes, no transport fake: the page's Test reaches the real route, which checks the reader on
127.0.0.1 over TLS with its own certificate while the Hub has another fingerprint pinned. The page shows the change and
Trust; Trust and its confirmation pin the reader's certificate."""
from __future__ import annotations

import json

import pytest

from spoolwarden import config, station_client

from test_af2_local_reader import reader  # noqa: F401
from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

FP_OTHER = "ab" * 32  # the fingerprint the Hub has pinned: not the reader's certificate


@pytest.fixture
def reader_on(hub_app):  # noqa: F811
    """The Label Reader module on, so the settings group shows the reader address and its test button."""
    cfg = config.load()
    cfg["modules"]["local_intake"] = True
    config.save(cfg)


def _drive(url: str) -> str:
    """The page script: tests the reader address, reads what the page shows, then trusts the new certificate."""
    return """
location.hash = "#settings/label-reader";
await pageUp();
await unlockWithCode();
const addr = await until(() => $('input[name="local_intake.url"]'), "the reader address");
typeInto(addr, %s);
$('[data-action="test-reader"]').click();
const trust = await until(() => $('[data-action="trust-reader-cert"]'), "the Trust button");
const said = !!(await maybe(() => $("main").textContent.includes(%s), 300));   // the text may follow the button
const r = { text: said, main: $("main").textContent };
trust.click();
const ok = await until(() => $('dialog[open] [data-action="confirm"]'), "the trust dialog");
ok.click();
await until(() => !$('[data-action="trust-reader-cert"]'), "the Trust button gone after trusting");
return r;
""" % (json.dumps(url), json.dumps(T("settings_reader_cert_changed")))


def test_a_changed_certificate_of_a_real_tls_reader_can_be_trusted(reader_on, reader, hub, tmp_path):  # noqa: F811
    url, fp = reader
    station_client.pin_set("reader", url, FP_OTHER)
    out = drive(hub, tmp_path, "x0392tls", _drive(url))
    assert out["text"] is True, "the page did not say the certificate changed"
    assert " ".join(fp[i:i + 4] for i in range(0, 16, 4)) in out["main"], "the new fingerprint is not shown"
    assert station_client.pin_get("reader", url) == fp
