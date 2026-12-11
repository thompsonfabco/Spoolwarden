"""MR-AT-X0334: when the Hub's database comes back the screen reads its data again, and the database banner does not stack on the offline banner (RTA-X0334). The web app of the test fixtures of test_web_app_audit.py in a headless Chromium. The page's own controls are pressed; the transport
controls are those of w2c01_init.js (watch, hold, fake or patch a request).
The probe route and one page read answer 503 ent_db_unavailable, or the probe is out of reach, as the test says."""
from __future__ import annotations

import pytest

from test_web_app_audit import served_web  # noqa: F401  (the fixture)
from w3c01c_lib import drive_web

ARM_DB = """
window.__db = "up";
window.__fake["GET /intake/api/vendors"] = () => (window.__db === "down" ? { status: 503, json: { error: "ent_db_unavailable", message: "The database is down." } } : null);
window.__fake["GET /intake/api/storage"] = () => (window.__db === "down" ? { status: 503, json: { error: "ent_db_unavailable", message: "The database is down." } } : null);
"""  # transport control: the probe route and one page read answer 503 ent_db_unavailable until the test says the database is back

DRIVE_DB_BACK = """
location.hash = "#spools";
await until(() => $(".spools__results"), "the spools screen");
window.__db = "down";
api("storage").catch(() => {});
await until(() => $(".ent-db-banner"), "the database banner");
window.__db = "up";
const before = window.__calls.length;
$('.ent-db-banner [data-action="try-now"]').click();
await until(() => !$(".ent-db-banner"), "the banner to go");
await sleep(800);
const after = window.__calls.slice(before).map((c) => c.key).filter((k) => !k.includes("/api/vendors"));
return { after };
"""  # page script: the database banner, the database back, Try now; the requests the page sends besides the probe

ARM_STACK = """
window.__mode = "up";
window.__fake["GET /intake/api/vendors"] = () => (window.__mode === "down" ? { reject: true } : null);
window.__fake["GET /intake/api/storage"] = () => (window.__mode === "db" ? { status: 503, json: { error: "ent_db_unavailable", message: "The database is down." } } : null);
"""  # transport controls: the Hub is out of reach, then it answers a request with its database error

DRIVE_STACK = """
await until(() => $(".add__bar"), "the Add spools screen");
window.__mode = "down";
api("vendors").catch(() => {});
await until(() => $(".offline-banner"), "the offline banner");
window.__mode = "db";
await api("storage").catch(() => {});
await sleep(800);
return { offline: $$(".offline-banner").length, db: $$(".ent-db-banner").length };
"""  # page script: the offline banner, then a database error answer; the banners the page shows

@pytest.mark.parametrize("served_web", ["waiting"], indirect=True)
def test_the_screen_reads_its_data_again_when_the_database_is_back(served_web, tmp_path):
    out = drive_web(served_web.url, tmp_path, DRIVE_DB_BACK, ARM_DB)
    assert out["after"], "nothing was read again after the database came back: " + str(out)


@pytest.mark.parametrize("served_web", ["waiting"], indirect=True)
def test_a_database_error_does_not_stack_on_the_offline_banner(served_web, tmp_path):
    out = drive_web(served_web.url, tmp_path, DRIVE_STACK, ARM_STACK)
    assert out == {"offline": 0, "db": 1}, out

