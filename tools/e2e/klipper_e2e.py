"""The kit-side half of tools/e2e/klipper.sh: drive the Klipper bridge against a real Klipper + Moonraker.

usage: klipper_e2e.py single|toolchanger PRINTER_DATA
       klipper_e2e.py rollback PRINTER_DATA CURRENT_PACK_DIR EARLIER_PACK_DIR
(FK_STATE / FK_ETC point at scratch folders; Moonraker on 127.0.0.1:$SPOOLWARDEN_E2E_MOONRAKER_PORT and a fake Spoolman
on 127.0.0.1:$SPOOLWARDEN_E2E_SPOOLMAN_PORT are running, by default 7125 and 7912; rollback also needs
$SPOOLWARDEN_E2E_KLIPPER, the Klipper checkout). Exits non-zero on the first failed check.

rollback: with the current pack installed on the toolchanger variant, the tool spools and the spool-check setting are
set under both macro families; the earlier pack is installed over it (a rollback) and must read them; a spool change
under the earlier pack (and a load from this Hub, which must send the old gcode) must then be what the current pack,
installed again, restores.
"""
import ast
import configparser
import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from spoolwarden.bridge import registry
from spoolwarden.bridge.klipper.manager import KlipperFamily
from spoolwarden.spoolman import Spoolman

MR_PORT = int(os.environ.get("SPOOLWARDEN_E2E_MOONRAKER_PORT") or 7125)   # the scratch Moonraker's port
SM_PORT = int(os.environ.get("SPOOLWARDEN_E2E_SPOOLMAN_PORT") or 7912)    # the fake Spoolman's port
MR = f"http://127.0.0.1:{MR_PORT}"


def ok(msg):
    print(f"ok: {msg}", flush=True)


def wait_for(pred, timeout=20.0, what="condition"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return
        time.sleep(0.2)
    raise SystemExit(f"FAILED: timed out waiting for {what}")


def mr(path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(MR + path, data=data, method="POST" if data is not None else "GET",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)["result"]


def klippy_ready():
    return mr("/printer/info")["state"] == "ready"


def console(since):
    """Console lines (Moonraker's gcode store) newer than `since` (a time.time())."""
    return [g["message"] for g in mr("/server/gcode_store?count=200")["gcode_store"] if g["time"] >= since]


def gcode(script):
    return mr("/printer/gcode/script", {"script": script})


def spool_check(sm, data, pid, fam):
    """Review A2/A3: the print-start spool check on real Klipper (gcode_shell_command: the e2e stand-in)."""
    v = sm.post("vendor", {"name": 'Silk #2 "Co"; M112'})
    f = sm.post("filament", {"name": "Red;M112", "vendor_id": v["id"], "material": "PETG", "color_hex": "ff0000"})
    odd = sm.post("spool", {"filament_id": f["id"], "location": "Shelf C"})
    gcode(f"SET_ACTIVE_SPOOL ID={odd['id']}")
    wait_for(lambda: mr("/server/spoolman/spool_id")["spool_id"] == odd["id"], what="the odd spool active")
    gcode("SW_SPOOL_CHECK MODE=warn")
    t = time.time()
    canary = Path(data) / "fk-e2e-pwn"        # in this run's folder: a file left by an earlier run cannot fail the check
    canary.unlink(missing_ok=True)
    # a quote, $( ) and backticks in the sliced vendor: before the fix shlex raised and Klipper shut down
    gcode(f'_SW_SPOOL_CHECK FILAMENT="PLA" VENDOR="Jayo\'s $(touch {canary}) `id`"')
    assert klippy_ready(), mr("/printer/info")
    out = console(t)
    assert any("Spool mismatch" in m for m in out), out
    assert not canary.exists()
    ok("spool check, warn: a vendor with a quote, $( ) and backticks; Klipper stays ready, the mismatch is shown")
    gcode("FK_SPOOL_CHECK MODE=cancel")            # the earlier name: an alias that keeps both settings equal
    assert macro("SW_SPOOL_CHECK")["mode"] == "cancel", macro("SW_SPOOL_CHECK")
    gcodes = Path(data) / "gcodes"
    # a slicer start gcode written for an earlier pack calls the earlier name
    (gcodes / "check.gcode").write_text('_FK_SPOOL_CHECK FILAMENT="PLA" VENDOR="SUNLU"\n' + "G4 P1000\n" * 30)
    t = time.time()
    mr("/printer/print/start?filename=check.gcode", {})
    wait_for(lambda: mr("/printer/objects/query?print_stats=state")["status"]["print_stats"]["state"] == "cancelled",
             45, "the mismatched print to be cancelled")
    assert klippy_ready(), mr("/printer/info")
    out = console(t)
    err = [m for m in out if m.startswith("!! Spool mismatch")]
    assert err, out
    assert not any("Red;M112" in m or '"Co"' in m for m in out), out      # the Spoolman names, never raw
    ok("spool check, cancel: the print was cancelled through Moonraker; only safe characters reached gcode "
       "(set and called under the earlier names)")
    gcode("SW_SPOOL_CHECK MODE=warn")
    gcode("CLEAR_ACTIVE_SPOOL")


def main(variant, data):
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    sm = Spoolman(f"http://127.0.0.1:{SM_PORT}")
    sm.ensure_fields()
    v = sm.post("vendor", {"name": "SUNLU"})
    f = sm.post("filament", {"name": "PLA+ Grey", "vendor_id": v["id"], "material": "PLA", "color_hex": "8a8c8e"})
    a = sm.post("spool", {"filament_id": f["id"], "location": "Shelf A"})
    b = sm.post("spool", {"filament_id": f["id"], "location": "Shelf B"})
    pid = registry.add_klipper("E2E", "127.0.0.1", MR_PORT).serial
    fam = KlipperFamily(sm, backoff=(0.5, 4.0))
    fam.start()
    try:
        state = fam.wait_settled(pid, 20)
        want = "connected" if variant == "toolchanger" else "unknown_model"
        assert state == want, f"state {state}, wanted {want}"
        ok(f"connected to real Moonraker, state {state}, verified={fam.verified(pid)}")
        # a Moonraker restart: the bridge notices, and only this reconnect sets up again
        conn = fam._conns[pid]
        wait_for(lambda: conn.sub.connected, what="the websocket")
        setups, setup = [], conn._setup
        conn._setup = lambda: setups.append(1) or setup()
        mr("/server/restart", {})
        wait_for(lambda: not conn.sub.connected, 30, "the websocket to drop")
        wait_for(lambda: conn.sub.connected and setups and fam.state(pid) == state, 60, "the bridge to come back")
        conn._setup = setup
        ok(f"Moonraker restarted: reconnected and set up again ({len(setups)} set-up)")
        st = fam.status(pid)
        assert st["gcode_state"] == "IDLE", st["gcode_state"]
        # real Moonraker's own answer, and the kit agrees where it points: the printer here is on the kit's machine
        connected = mr("/server/spoolman/status")["spoolman_connected"]
        assert isinstance(connected, bool), connected
        want_warning = "Moonraker cannot reach its Spoolman: usage is not getting there" if not connected else None
        assert st["spoolman_warning"] == want_warning, st["spoolman_warning"]
        ok(f"Moonraker's Spoolman is the kit's; Moonraker says connected={connected}")
        if variant == "single":
            r = fam.load(sm, pid, "T0", a["id"], False, sealed_location="Sealed stock")
            assert r["confirmed"] is True, r["problems"]
            assert mr("/server/spoolman/spool_id")["spool_id"] == a["id"]
            assert sm.get(f"spool/{a['id']}")["location"] == "E2E – T0"
            ok("load T0: SET_ACTIVE_SPOOL confirmed by Moonraker, Spoolman location moved")
            mr("/printer/gcode/script", {"script": f"SET_ACTIVE_SPOOL ID={b['id']}"})
            wait_for(lambda: sm.get(f"spool/{b['id']}")["location"] == "E2E – T0", what="follow mode")
            assert sm.get(f"spool/{a['id']}")["location"] == "Shelf A"
            ok("tap (SET_ACTIVE_SPOOL on the printer): follow mode moved the spools")
            gcodes = Path(data) / "gcodes"
            # long enough for Moonraker's history to see it print (a print of a second or two can be missed)
            (gcodes / "e2e.gcode").write_text("M117 Spoolwarden e2e\n" + "G4 P1000\n" * 8 + "M117 done\n")
            mr("/printer/print/start?filename=e2e.gcode", {})
            wait_for(lambda: fam.status(pid)["gcode_state"] == "FINISH", 60, "the print to finish")
            wait_for(lambda: fam.usage(pid, 1), 30, "a usage entry")
            e = fam.usage(pid, 1)[0]
            assert e["source"] == "moonraker" and e["status"] == "completed", e
            ok(f"print finished: usage entry {e['id']} ({e['status']}, spool {e['spool_id']})")
            spool_check(sm, data, pid, fam)
        else:
            r = fam.load(sm, pid, "C1", a["id"], False, sealed_location="Sealed stock")
            assert r["confirmed"] is True, r["problems"]
            assert macro("_SW_TOOL_SPOOLS")["t1"] == a["id"] == macro("_FK_TOOL_SPOOLS")["t1"]
            ok("load C1: SW_SET_TOOL_SPOOL ran on real Klipper, tool 1 holds the spool under both names")
            wait_for(lambda: (mr("/server/database/item?namespace=lane_data")["value"].get("lane1") or {})
                     .get("spool_id") == a["id"], what="lane_data")
            ok("lane_data lane1 published to Moonraker's database")
            sv = saved(data)
            assert sv.get("sw_t1") == a["id"] == sv.get("fk_t1"), sv
            ok("the tool spool is saved in save_variables under both names")
            # a tag scan. This printer has no extruder, so no tool is active: the spool just becomes the active one
            gcode(f"_SW_TAG_SPOOL ID={b['id']}")
            wait_for(lambda: mr("/server/spoolman/spool_id")["spool_id"] == b["id"], what="the tagged spool active")
            ok("a tag scan with no active tool sets the active spool")
            # what it sends when a tool is active (render_tag_macro.py, in klipper.sh), and that it lasts a tool change
            c = sm.post("spool", {"filament_id": f["id"], "location": "Shelf C"})
            gcode(f"FK_SET_TOOL_SPOOL TOOL=2 ID={c['id']}")     # an earlier Hub's gcode: the alias
            assert macro("_SW_TOOL_SPOOLS")["t2"] == c["id"] == macro("_FK_TOOL_SPOOLS")["t2"]
            gcode("_SW_TOOL_CHANGED T=2")
            wait_for(lambda: mr("/server/spoolman/spool_id")["spool_id"] == c["id"], what="tool 2's spool active")
            gcode("_FK_TOOL_CHANGED T=2")                        # a tool-change macro written for an earlier pack
            time.sleep(1)
            assert mr("/server/spoolman/spool_id")["spool_id"] == c["id"], "a tool change lost the spool"
            ok("a spool in the tool table lasts a tool change (and the earlier names work as aliases)")
    finally:
        fam.stop()


def install(pack_dir, data):
    """Install a pack from pack_dir as klipper.sh does; it restarts Klipper and Moonraker."""
    subprocess.run(["sh", str(Path(pack_dir) / "fk-printer-pack.sh"), "install", "--data", data, "--moonraker", MR,
                    "--klipper", os.environ["SPOOLWARDEN_E2E_KLIPPER"], "--parts", "spool,check,moonraker",
                    "--spoolman", f"http://127.0.0.1:{SM_PORT}", "--yes"], check=True)


def has_macros(present, absent):
    try:
        objs = set(mr("/printer/objects/list")["objects"]) if klippy_ready() else set()
    except OSError:
        return False
    return {f"gcode_macro {m}" for m in present} <= objs and not {f"gcode_macro {m}" for m in absent} & objs


def rollback(data, current, earlier):
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    sm = Spoolman(f"http://127.0.0.1:{SM_PORT}")
    sm.ensure_fields()
    v = sm.post("vendor", {"name": "SUNLU"})
    f = sm.post("filament", {"name": "PLA+ Grey", "vendor_id": v["id"], "material": "PLA", "color_hex": "8a8c8e"})
    x, y, z = (sm.post("spool", {"filament_id": f["id"], "location": "Shelf R"})["id"] for _ in range(3))
    gcode(f"SW_SET_TOOL_SPOOL TOOL=3 ID={x}")
    gcode(f"FK_SET_TOOL_SPOOL TOOL=4 ID={y}")
    gcode("SW_SPOOL_CHECK MODE=cancel")
    for table in ("_SW_TOOL_SPOOLS", "_FK_TOOL_SPOOLS"):
        assert (macro(table)["t3"], macro(table)["t4"]) == (x, y), macro(table)
    assert macro("FK_SPOOL_CHECK")["mode"] == "cancel"
    sv = saved(data)
    assert (sv.get("sw_t3"), sv.get("fk_t3"), sv.get("sw_t4"), sv.get("fk_t4")) == (x, x, y, y), sv
    assert sv.get("sw_spool_check") == "cancel" == sv.get("fk_spool_check"), sv
    ok("current pack: tool spools and the spool check are kept under both names, in the macros and save_variables")

    install(earlier, data)
    wait_for(lambda: has_macros(["_FK_TOOL_SPOOLS"], ["_SW_TOOL_SPOOLS"]), 120, "the earlier pack's macros")
    wait_for(lambda: macro("_FK_TOOL_SPOOLS")["t3"] == x and macro("_FK_TOOL_SPOOLS")["t4"] == y, 10,
             "the earlier pack to restore the tool spools")
    wait_for(lambda: macro("FK_SPOOL_CHECK")["mode"] == "cancel", 10, "the earlier pack to restore the spool check")
    ok("rollback: the earlier pack restores the tool spools and the spool check that the current pack set")

    # a tag tap: nfc2klipper sends the gcode the current pack wrote into nfc2klipper.cfg, which an earlier pack never
    # rewrites. No tool is active on this printer, so the spool must become the active one.
    w = sm.post("spool", {"filament_id": f["id"], "location": "Shelf T"})["id"]
    for line in tap_gcode(current):
        gcode(line.replace("{spool}", str(w)))
    wait_for(lambda: mr("/server/spoolman/spool_id")["spool_id"] == w, 10, "the tapped spool to be active")
    ok("earlier pack: a tag tap with the gcode the current pack wrote for nfc2klipper sets the spool")

    gcode(f"FK_SET_TOOL_SPOOL TOOL=3 ID={z}")
    gcode("FK_SPOOL_CHECK MODE=off")
    pid = registry.add_klipper("E2E-R", "127.0.0.1", MR_PORT).serial
    fam = KlipperFamily(sm, backoff=(0.5, 4.0))
    fam.start()
    try:
        assert fam.wait_settled(pid, 30) == "connected"
        r = fam.load(sm, pid, "C5", z, False, sealed_location="Sealed stock")
        assert r["confirmed"] is True, r["problems"]
        assert macro("_FK_TOOL_SPOOLS")["t5"] == z, macro("_FK_TOOL_SPOOLS")
    finally:
        fam.stop()
    ok("earlier pack: a spool change on the printer, and a load from this Hub (sent under the old name) both land")

    install(current, data)
    wait_for(lambda: has_macros(["_FK_TOOL_SPOOLS", "_SW_TOOL_SPOOLS"], []), 120, "the current pack's macros")
    want = {"t3": z, "t4": y, "t5": z}
    for table in ("_SW_TOOL_SPOOLS", "_FK_TOOL_SPOOLS"):
        wait_for(lambda: {k: macro(table)[k] for k in want} == want, 10, f"{table} restored")
    for check in ("SW_SPOOL_CHECK", "FK_SPOOL_CHECK"):
        wait_for(lambda: macro(check)["mode"] == "off", 10, f"{check} restored")
    ok("roll forward: the current pack restores what was changed under the earlier pack, under both names")
    gcode("SW_SPOOL_CHECK MODE=warn")


def tap_gcode(pack_dir):
    """The setting_gcode lines the pack in pack_dir writes into nfc2klipper.cfg ({spool} left in)."""
    spec = importlib.util.spec_from_file_location("e2e_sw_pack", Path(pack_dir) / "sw_pack.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out = mod.nfc_config('setting_gcode = """\nX\n"""\n', "tty:USB0:pn532", "", MR, False)
    lines = re.search(r'(?ms)^setting_gcode = """\n(.*?)"""', out).group(1).splitlines()
    assert lines, out
    return lines


def macro(name):
    """A gcode macro's variables on the printer (None when Klipper has no such macro)."""
    return mr(f"/printer/objects/query?gcode_macro%20{name}")["status"].get(f"gcode_macro {name}")


def saved(data):
    """save_variables' file, read as Klipper reads it."""
    cfg = configparser.ConfigParser()
    cfg.read(Path(data) / "config" / "variables.cfg")
    return {k: ast.literal_eval(v) for k, v in (cfg["Variables"].items() if cfg.has_section("Variables") else [])}


if __name__ == "__main__":
    if sys.argv[1] == "rollback":
        rollback(sys.argv[2], sys.argv[3], sys.argv[4])
    else:
        main(sys.argv[1], sys.argv[2])
