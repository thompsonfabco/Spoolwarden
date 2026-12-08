"""D3: the bridge and the printer pack's new macro family on a toolchanger, against FakeMoonraker: a printer with a
current pack gets the new gcode, one with an earlier pack the old gcode, and a printer whose pack was rolled back while
the Hub ran gets the old gcode once Klipper has restarted."""
import time

import pytest

from spoolwarden import newnames
from spoolwarden.bridge import registry
from spoolwarden.bridge.klipper import hardware as kh
from spoolwarden.bridge.klipper.adapters import toolchanger
from spoolwarden.bridge.klipper.manager import KlipperFamily
from spoolwarden.spoolman import Spoolman

OLD_HIDDEN, OLD = (old for old, _new in toolchanger.FAMILIES)              # the earlier pack's macro prefixes
OLD_SPOOLS = f"gcode_macro {OLD_HIDDEN}TOOL_SPOOLS"                         # the tool table under the old name
NEW_SPOOLS = f"gcode_macro {newnames.MACRO_PREFIX_HIDDEN}TOOL_SPOOLS"        # the tool table under the new name
NEW_SET = newnames.MACRO_PREFIX + "SET_TOOL_SPOOL"                           # the set-tool-spool macro, new name
BASE_OBJECTS = ["print_stats", "toolhead", "extruder", "extruder1", "heater_bed", "virtual_sdcard",
                "gcode_macro FK_UNVERIFIED_M1D"]                             # an M1D-like printer without the pack


def wait_for(pred, timeout=8.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.03)
    return False


@pytest.fixture
def env(tmp_path, monkeypatch):
    for name in ("etc", "state"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(tmp_path / name))   # the new name wins over the old
    kh._reset_cache()
    yield
    kh._reset_cache()


@pytest.fixture
def sm(spoolman_url):
    s = Spoolman(spoolman_url)
    s.ensure_fields()
    return s


def _spool(sm):
    v = sm.post("vendor", {"name": "SUNLU"})
    f = sm.post("filament", {"name": "PLA+ Grey", "vendor_id": v["id"], "material": "PLA", "color_hex": "8a8c8e"})
    return sm.post("spool", {"filament_id": f["id"], "location": "Shelf 1"})


def _printer(moonraker, *tables):
    moonraker.objects = BASE_OBJECTS + list(tables)
    for t in tables:
        moonraker.status[t] = {f"t{i}": 0 for i in range(16)}


def _set_lines(moonraker):
    return [s for s in moonraker.gcode_log if "SET_TOOL_SPOOL" in s]


@pytest.fixture
def family(env, moonraker, sm):
    fam = KlipperFamily(sm, backoff=(0.1, 0.4))
    yield fam
    fam.stop()


def test_a_printer_with_the_current_pack_gets_the_new_gcode(moonraker, sm, family):
    _printer(moonraker, OLD_SPOOLS, NEW_SPOOLS)
    pid = registry.add_klipper("M1D", moonraker.host, moonraker.port).serial
    family.start()
    assert family.wait_settled(pid, 8) == "connected"
    s = _spool(sm)
    r = family.load(sm, pid, "C1", s["id"], False, sealed_location="Sealed stock")
    assert r["confirmed"] is True, r["problems"]
    assert _set_lines(moonraker) == [f"{NEW_SET} TOOL=1 ID={s['id']}"]
    assert moonraker.status[NEW_SPOOLS]["t1"] == s["id"] == moonraker.status[OLD_SPOOLS]["t1"]


def test_a_printer_with_an_earlier_pack_gets_the_old_gcode(moonraker, sm, family):
    _printer(moonraker, OLD_SPOOLS)
    pid = registry.add_klipper("M1D", moonraker.host, moonraker.port).serial
    family.start()
    assert family.wait_settled(pid, 8) == "connected"
    s = _spool(sm)
    r = family.load(sm, pid, "C1", s["id"], False, sealed_location="Sealed stock")
    assert r["confirmed"] is True, r["problems"]
    assert _set_lines(moonraker) == [f"{OLD}SET_TOOL_SPOOL TOOL=1 ID={s['id']}"]


def test_a_pack_rolled_back_while_the_hub_runs_gets_the_old_gcode_after_klipper_restarts(moonraker, sm, family):
    _printer(moonraker, OLD_SPOOLS, NEW_SPOOLS)
    pid = registry.add_klipper("M1D", moonraker.host, moonraker.port).serial
    family.start()
    assert family.wait_settled(pid, 8) == "connected"
    conn = family._conn(pid)
    assert wait_for(lambda: NEW_SPOOLS in conn.status)
    # the earlier pack is installed again: Klipper restarts without the new macros
    moonraker.objects = [o for o in moonraker.objects if o != NEW_SPOOLS]
    del moonraker.status[NEW_SPOOLS]
    assert wait_for(lambda: moonraker.event("notify_klippy_ready") or NEW_SPOOLS not in conn.status)
    s = _spool(sm)
    r = family.load(sm, pid, "C1", s["id"], False, sealed_location="Sealed stock")
    assert r["confirmed"] is True, r["problems"]
    assert _set_lines(moonraker) == [f"{OLD}SET_TOOL_SPOOL TOOL=1 ID={s['id']}"]
