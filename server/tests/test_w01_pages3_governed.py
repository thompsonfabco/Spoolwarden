"""Trusted computers while Enterprise sign-in decides the switch (W01-SEC row 20): GET trust says `governed`, turning the switch
on is refused and leaves setup_trusted.xml as it is, off still works, and the Enterprise tab links back to Settings > Security."""
from __future__ import annotations

import pytest

from spoolwarden import trusted
from spoolwarden.enterprise import users
from test_enterprise_c3_fixes import ADMIN_PW, CODE, ORIGIN, _make_page_and_client, _multiuser, _signed_in, enterprise_env  # noqa: F401
from test_hub_enterprise_lock import PRELUDE, _start_enterprise_hub
from test_hub_presets_ui import T, _drive

GOVERNED = {"enabled": False, "trusted": False, "id": None, "name": None, "expires": None, "days": 90, "governed": True}  # GET trust under the policy


def _admin():
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(mfa_require_admins=False, mfa_require_all_local=False)
    _, client = _make_page_and_client()
    return _signed_in(client, boss, kind="browser", auth_method="local", seal=True)


@pytest.mark.parametrize("stored", [True, False])
def test_governed_is_told_and_only_turning_it_on_is_refused(enterprise_env, stored):
    client = _admin()
    trusted.set_enabled(stored)
    assert client.get("/setup/api/trust").json() == GOVERNED
    before = trusted._path().read_bytes()
    r = client.post("/setup/api/trust/enabled", headers=ORIGIN, json={"code": CODE, "enabled": True})
    assert r.status_code == 409 and r.json()["error"] == "Set by Enterprise policy", r.text
    assert trusted._path().read_bytes() == before
    r = client.post("/setup/api/trust/enabled", headers=ORIGIN, json={"code": CODE, "enabled": False})
    assert r.status_code == 200, r.text
    assert trusted.enabled() is False


def test_the_enterprise_tab_links_to_settings_security(enterprise_env, tmp_path):
    running = _start_enterprise_hub("non_multiuser")
    try:
        out = _drive(running.url + "/setup", tmp_path, PRELUDE + r"""
location.hash = "#enterprise";
await until(() => SW.lock && SW.lock.state === "locked", "the page");
SW.setLock("unlocked", { code: "__ENT_CODE__" });
const link = await until(() => $('.ent__panel a[href="#settings/security"]'), "the link to Security");
const said = text(link);
link.click();
await until(() => location.hash === "#settings/security" && shown($("#set-security")), "the Security group");
return { said };
""".replace("__ENT_CODE__", CODE))
    finally:
        running.stop()
    assert out == {"said": T("ent_security_open")}
