"""HTTP-01 deployment guidance belongs on the ACME card before renewal."""
import json
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]  # Locate the setup panel and catalogs independently of the working directory.


def test_acme_card_shows_guidance_separately_from_save_feedback():
    panel = (ROOT / "server/spoolwarden/setup_static/setup_enterprise_sso.js").read_text(encoding="utf-8")
    card = panel.split('SW.t("ent_acme_title")', 1)[1].split("acmeSave, acmeRenew", 1)[0]
    assert 'SW.t("ent_acme_http01_hint")' in card
    assert 'say(acmeBox, SW.t("ent_acme_saved"), true)' in panel


@pytest.mark.parametrize(("locale", "unchecked", "terms"), [
    ("en", "has not been checked", ("retry", "unchanged", "authenticate", "inbound", "outbound", "proxy")),
    ("de", "nicht geprüft", ("erneut", "unverändert", "authentifizieren", "eingehend", "ausgehend", "proxy")),
    ("ru", "не проверена", ("повторите", "без изменений", "аутентификац", "входящ", "исходящ", "прокси")),
])
def test_acme_deployment_and_save_guidance(locale, unchecked, terms):
    catalog = json.loads((ROOT / "strings" / f"{locale}.json").read_text(encoding="utf-8"))
    hint = catalog["ent_acme_http01_hint"]
    assert "TCP 80" in hint
    assert "CONNECT" in hint
    for term in ("HTTP-01", "80", "/.well-known/acme-challenge/", "Hub", "HTTPS", "DNS", "Remote", "Certbot", *terms):
        assert term.lower() in hint.lower()
    assert unchecked in catalog["ent_acme_saved"].lower()
