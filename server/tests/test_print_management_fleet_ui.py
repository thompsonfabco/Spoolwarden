"""Drive the Production tab in the released shell with private fleet fixture data."""
import pytest

from test_hub_analytics import _drive
from test_hub_page_audit import hub, hub_app  # noqa: F401 -- real Hub shell and shared browser fixtures

pytestmark = pytest.mark.browser_audit  # Schedule with the bounded browser worker partition.


@pytest.mark.parametrize("look", ["console", "workbench", "panes", "palette"])
def test_production_views_keyboard_and_theme(hub, tmp_path, look):
    script = """
    await until(() => window.S && window.api, "Hub ready");
    window.S.modules.push({name:"print_management", on:true});
    const ordinary = {rbac:false,user:{id:"operator",role:"operator"},permissions:{"production.fleet.view":1}};
    window.S.enterprise = ordinary;
    const {fleetVisible} = await import("/setup/setup_production.js");
    const operatorCanRead = fleetVisible();
    window.S.enterprise = {...ordinary,user:{id:"admin",role:"administrator"},permissions:{"production.fleet.view":2}};
    const adminCanRead = fleetVisible();
    window.S.enterprise = {...ordinary,user:{id:"viewer",role:"viewer"},permissions:{}};
    const deniedUnmapped = !fleetVisible();
    window.S.enterprise = {...ordinary,user:{...ordinary.user,restrictions:["change_password"]}};
    const deniedRestricted = !fleetVisible();
    window.S.enterprise = {...ordinary,user:null};
    const deniedAnonymous = !fleetVisible();
    window.S.enterprise = ordinary;
    const rawApi = window.api;
    const printer = {id:"Workshop",owner_id:"operator",family:"klipper",connectivity:"stale",execution:"unknown",
      sampled_at:"2026-01-01T01:00:00Z",reported_at:"2026-01-01T00:55:00Z",readiness:"unconfirmed"};
    const requested = [];
    window.api = async (path, ...args) => {
      if (!path.startsWith("production/fleet")) return rawApi(path,...args);
      requested.push(path);
      return path.includes("/Workshop") ? {...printer,runs:[],more:false} : {printers:[printer],more:false};
    };
    location.hash = "#production";
    const anchor = await until(() => document.querySelector('[data-production] li a'), "fleet printer");
    anchor.focus();
    const keyboard = document.activeElement === anchor && anchor.tabIndex === 0;
    anchor.click();
    const detail = await until(() => [...document.querySelectorAll('[data-production] h2')].find(x=>x.textContent==="Workshop"), "printer detail");
    const root = detail.closest("[data-production]");
    const visible = root.textContent;
    const themes = [];
    for (const scheme of ["light", "dark"]) {
      window.__drive(JSON.stringify({scheme, reducedMotion:"reduce"}));
      await until(() => matchMedia("(prefers-color-scheme: "+scheme+")").matches &&
        matchMedia("(prefers-reduced-motion: reduce)").matches, "device preferences");
      themes.push({scheme, noMotion:[...root.querySelectorAll("*")].every(x=>getComputedStyle(x).animationName==="none"),
        detail:root.isConnected && root.textContent.includes("Workshop")});
    }
    const noCommands = !root.querySelector('button, form, [role="switch"]');
    const pageOverflow = document.documentElement.scrollWidth - document.documentElement.clientWidth;
    window.S.enterprise.permissions = {};
    location.hash = "#production?status=offline";
    await until(() => document.querySelector('[data-production] p[role="status"]'), "permission state");
    return {operatorCanRead, adminCanRead, deniedUnmapped, deniedRestricted, deniedAnonymous, keyboard, visible, themes, noCommands, overflow:pageOverflow, requested, denied:document.querySelector('[data-production]').textContent};
    """
    result = _drive(hub, tmp_path, script, width=390, look=look)
    assert all(result[key] for key in ("operatorCanRead", "adminCanRead", "deniedUnmapped", "deniedRestricted", "deniedAnonymous"))
    assert result["keyboard"] and result["noCommands"]
    assert result["themes"] == [{"scheme": s, "noMotion": True, "detail": True} for s in ("light", "dark")]
    assert result["overflow"] <= 1
    assert all(word in result["visible"] for word in ("Stale", "Unconfirmed", "Observed runs"))
    assert result["denied"] == "You do not have access to this fleet."
    assert len(result["requested"]) == 2


def test_open_fleet_expires_without_a_response_and_releases_refresh(hub, tmp_path):
    script = """
    await until(() => window.S && window.api, "Hub ready");
    window.S.modules.push({name:"print_management", on:true});
    window.S.enterprise = {user:{id:"operator"},permissions:{"production.fleet.view":1}};
    const rawApi = window.api, rawTimer = window.setTimeout;
    const timers = new Set();
    window.setTimeout = (fn, ms, ...args) => {
      if (fn.name !== "refresh" || ms !== 10000) return rawTimer(fn, ms, ...args);
      const timer = rawTimer(() => { timers.delete(timer); fn(); }, 300);
      timers.add(timer);
      return timer;
    };
    const rawClear = window.clearTimeout;
    window.clearTimeout = id => { timers.delete(id); rawClear(id); };
    let count = 0, fail;
    window.api = async (path, ...args) => {
      if (!path.startsWith("production/fleet")) return rawApi(path,...args);
      ++count;
      if (count > 1) return new Promise((_,reject) => { fail = reject; });
      return {id:"Workshop", owner_id:"operator", connectivity:"online",execution:"printing", fresh_for_ms:1000,
        sampled_at:new Date().toISOString(), reported_at:new Date().toISOString(), runs:[],more:false};
    };
    location.hash = "#production?id=Workshop";
    const screen = () => document.querySelector("[data-production]")?.textContent || "";
    await until(() => screen().includes("Printing"), "initial online printer");
    await until(() => fail && screen().includes("Stale") && !screen().includes("Printing"), "expiry during refresh");
    fail(Object.assign(new Error("store unavailable"), {status:503}));
    await until(() => screen().includes("Fleet observations are unavailable."), "failed refresh clears facts");
    const cleared = !screen().includes("Workshop");
    location.hash = "#overview";
    await until(() => !document.querySelector("[data-production]"), "leave Production");
    await sleep(450);
    return {cleared, count, timers:timers.size};
    """
    assert _drive(hub, tmp_path, script) == {"cleared": True, "count": 2, "timers": 0}
