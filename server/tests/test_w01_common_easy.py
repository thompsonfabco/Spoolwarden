"""Small W01 gaps: Hub rows of web push and the update schedule, the names-for-this-page and passphrase pointers, and the
place to correct a spool Moonraker recorded."""
from __future__ import annotations

from spoolwarden import config, helper as setup_helper
from spoolwarden.bridge import family
from spoolwarden.cli import help_text
from spoolwarden.helper import ops_storage
from spoolwarden.setup_page import proxy
from test_setup_page import CODE, env  # noqa: F401


def _call(**req):
    return setup_helper.handle({"code": CODE, "client": "192.0.2.20", **req})


def test_the_page_saves_web_push_and_the_update_schedule(env, monkeypatch):
    restarted = []  # one entry per restart asked for: "web" or "kit"
    monkeypatch.setattr(ops_storage, "_restart_web", lambda: restarted.append("web"))
    monkeypatch.setattr(ops_storage, "_restart_kit", lambda: restarted.append("kit"))
    assert _call(op="general", key="web.push", value=True)["ok"] and config.load()["web"]["push"] is True
    assert restarted == ["web"]
    assert _call(op="general_group", values={"web.push": True, "updates.schedule": "weekly"})["ok"]
    assert config.load()["updates"]["schedule"] == "weekly" and restarted == ["web"]     # web.push did not change
    assert _call(op="general_group", values={"web.push": False})["ok"] and restarted == ["web", "web"]
    refused = _call(op="general", key="updates.schedule", value="hourly")
    assert refused["ok"] is False and refused["status"] == 400 and config.load()["updates"]["schedule"] == "weekly"


def test_the_refused_name_and_the_passphrase_help_point_at_settings_security():
    assert "Settings > Security, Names for this page" in proxy.bad_host_text()
    (row,) = [r for r in help_text._COMMAND_TABLE if r[0] == "`web passphrase`"]
    assert row[2] == "{nav_settings} > {settings_group_security}, {settings_security_passphrase_label}"


def test_a_moonraker_entry_is_corrected_on_the_hub_when_the_stock_is_the_hubs():
    own = family.recorded_by_moonraker_text({"inventory_backend": "native"})
    assert "on the Hub" in own and "Update weight" in own and "spoolwarden spool weigh" in own
    assert "on the Hub" not in family.recorded_by_moonraker_text({})                     # other stock: not corrected here
