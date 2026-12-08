import copy
import json
import pathlib
import threading

import pytest

from spoolwarden import inventory, profiles, storage
from spoolwarden.bridge import ams, connection, loading, registry, slottest
from spoolwarden.bridge.connection import Manager, PrinterOffline, UnknownPrinter
from spoolwarden.bridge.registry import Printer
from spoolwarden.inventory_client import InventoryClient
from spoolwarden.inventory import mutations as inv_mutations
from fakes.fake_paho import FakeClient, FakePrinter

SERIAL = "S1"
NAME = "Office H2D"
LOC_A2 = "Office H2D – AMS A2"
REPORT = {
    "gcode_state": "IDLE",
    "ams": {"ams": [
        {"id": "0", "tray": [
            {"id": "0", "tray_type": "PLA", "tray_color": "FF0000FF", "tray_info_idx": "Pa111111",
             "nozzle_temp_min": "190", "nozzle_temp_max": "230", "tray_sub_brands": ""},
            {"id": "1", "tray_type": "PETG", "tray_color": "1A1A1AFF", "tray_info_idx": "Pa735293",
             "nozzle_temp_min": "235", "nozzle_temp_max": "250", "tray_sub_brands": ""},
            {"id": "2"},
            {"id": "3"},
        ]},
        {"id": "128", "tray": [{"id": "0"}]},
    ]},
    "vt_tray": {"id": "254", "tray_type": "TPU", "tray_color": "FFFFFFFF", "tray_info_idx": "Pa444444",
                "nozzle_temp_min": "220", "nozzle_temp_max": "240", "tray_sub_brands": ""},
}


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    monkeypatch.setattr(connection, "PUSHALL_AFTER_COMMAND", 0.05)
    monkeypatch.setattr(connection, "COMMAND_TIMEOUT", 1.0)
    monkeypatch.setattr(loading, "CONFIRM_TIMEOUT", 1.0)


CAPTURE = json.loads((pathlib.Path(__file__).parent / "data" / "h2d_pushall.json").read_text(encoding="utf-8"))
H2D_IDLE = {**copy.deepcopy(CAPTURE["print"]), "gcode_state": "IDLE"}   # the real capture, idle; no nozzle field


@pytest.fixture
def report():
    return REPORT


@pytest.fixture
def rig(report):
    clients = []

    def factory(cid):
        c = FakeClient(cid)
        clients.append(c)
        return c
    m = Manager(client_factory=factory)
    registry.upsert(Printer(SERIAL, NAME, "O1D", "10.0.0.5", "13572468", True))
    m.sync()
    printer = FakePrinter(clients[0], report)
    clients[0].connected(0)
    assert m.wait_report(SERIAL, lambda r: "ams" in r, 2) is not None
    yield m, printer, clients[0]
    m.stop()


@pytest.fixture
def sm(spoolman_url):
    s = InventoryClient(spoolman_url)
    s.ensure_fields()
    return s


@pytest.fixture
def fil(sm):
    v = sm.post("vendor", {"name": "SUNLU"})
    return sm.post("filament", {"name": "PLA+ Grey", "vendor_id": v["id"], "material": "PLA",
                                "color_hex": "8a8c8e", "density": 1.24})


def spool(sm, fil, location, prev=None):
    extra = {} if prev is None else {"prev_location": json.dumps(prev)}
    return sm.post("spool", {"filament_id": fil["id"], "location": location, "extra": extra})


PRESET = profiles.PresetRef(filament_id="P8a1b2c3", name="SUNLU PLA+ Grey @Bambu Lab H2D 0.4 nozzle",
                            nozzle_temp_min=200, nozzle_temp_max=230, filament_type="PLA", setting_id="PFUS9")


class FakePresets:
    def __init__(self, preset=PRESET):
        self.preset = preset
        self.calls = []

    def __call__(self, filament, model, nozzle_mm):
        self.calls.append((filament["id"], model, nozzle_mm))
        return self.preset


def settings(client):
    return [b["print"] for _, b in client.published if b.get("print", {}).get("command") == "ams_filament_setting"]


def at(sm, location):
    return [s for s in sm.get("spool") if s.get("location") == location]


def prev(s):
    v = (s.get("extra") or {}).get("prev_location")
    return None if v is None else inventory.prev_entry(s)[0]


def test_load_writes_the_slot_then_inventory(rig, sm, fil):
    m, printer, client = rig
    printer.push({"nozzle_diameter": "0.6",            # not in the real capture: added here; a top-level value
                  "device": {"nozzle": {"info": [{"id": 0, "diameter": 0.2}]}}})   # wins over the per-nozzle list
    s = spool(sm, fil, "Rack 1")
    presets = FakePresets()
    r = loading.load(m, sm, SERIAL, "A2", s["id"], False, preset_for=presets)
    assert presets.calls == [(fil["id"], "O1D", 0.6)]
    assert r["nozzle_mm"] == 0.6 and r["nozzle_assumed"] is False
    (w,) = settings(client)
    assert (w["ams_id"], w["tray_id"]) == (0, 1)
    assert w["tray_info_idx"] == "P8a1b2c3" and w["tray_color"] == "8A8C8EFF" and w["tray_type"] == "PLA"
    assert (w["nozzle_temp_min"], w["nozzle_temp_max"]) == (200, 230)
    assert w["setting_id"] == "PFUS9"
    t = printer.tray(0, 1)
    assert t["tray_info_idx"] == "P8a1b2c3" and t["tray_color"] == "8A8C8EFF"
    got = sm.get(f"spool/{s['id']}")
    assert got["location"] == LOC_A2 and prev(got) == "Rack 1"
    assert r["confirmed"] is True and r["dry_run"] is False
    assert r["spool"]["id"] == s["id"] and r["spool"]["location"] == LOC_A2
    assert r["slot"] == {"label": "A2", "ams_id": 0, "tray_id": 1, "location": LOC_A2}
    assert r["preset"]["filament_id"] == "P8a1b2c3" and r["preset"]["name"] == PRESET.name
    assert r["preset"]["filament_type"] == "PLA"


def test_tray_type_is_the_preset_type(rig, sm, fil):
    """tray_type is the preset's Bambu filament_type, not the Spoolman material; temps are the preset's ints."""
    m, printer, client = rig
    s = spool(sm, fil, "Rack 1")
    ref = profiles.PresetRef(filament_id="P8a1b2c3", name="SUNLU PLA+ Grey @Bambu Lab H2D 0.4 nozzle",
                             nozzle_temp_min=190, nozzle_temp_max=230, filament_type="PLA-CF", setting_id="")
    r = loading.load(m, sm, SERIAL, "A2", s["id"], True, preset_for=FakePresets(ref))
    cmd = r["command"]
    assert cmd["tray_type"] == "PLA-CF" and cmd["setting_id"] == ""
    assert (cmd["nozzle_temp_min"], cmd["nozzle_temp_max"]) == (190, 230)
    assert type(cmd["nozzle_temp_min"]) is int and type(cmd["nozzle_temp_max"]) is int


def test_dry_run_writes_nothing(rig, sm, fil, spoolman_fake_store):
    m, printer, client = rig
    s = spool(sm, fil, "Rack 1")
    other = spool(sm, fil, LOC_A2, prev="Storage box 1")
    before = copy.deepcopy(spoolman_fake_store["spools"])
    r = loading.load(m, sm, SERIAL, "A2", s["id"], True, preset_for=FakePresets())
    assert settings(client) == [] and printer.writes == []
    assert spoolman_fake_store["spools"] == before
    assert r["dry_run"] is True and r["confirmed"] is None
    assert r["spool"]["location"] == LOC_A2 and prev(r["spool"]) == "Rack 1"
    assert r["command"]["tray_info_idx"] == "P8a1b2c3"
    assert r["moved_back"] == [{"id": other["id"], "location": "Storage box 1"}]


def test_no_preset_refuses_and_sends_nothing(rig, sm, fil, spoolman_fake_store):
    m, printer, client = rig
    s = spool(sm, fil, "Rack 1")
    before = copy.deepcopy(spoolman_fake_store["spools"])
    with pytest.raises(loading.NoPreset):
        loading.load(m, sm, SERIAL, "A2", s["id"], False, preset_for=FakePresets(None))
    with pytest.raises(loading.NoPreset):        # the real preset_for: no build yet, so no preset
        loading.load(m, sm, SERIAL, "A2", s["id"], False)
    assert settings(client) == [] and spoolman_fake_store["spools"] == before


def test_preset_for_without_a_build_returns_none():
    assert profiles.preset_for({"id": 1}, "O1D", 0.4) is None


@pytest.mark.parametrize("report", [H2D_IDLE])
@pytest.mark.parametrize("dry", [True, False])
def test_real_h2d_capture_without_nozzle_assumes_0_4(rig, sm, fil, dry):
    m, printer, client = rig
    assert "nozzle_diameter" not in CAPTURE["print"] and "nozzle" not in CAPTURE["print"].get("device", {})
    s = spool(sm, fil, "Rack 1")
    presets = FakePresets()
    r = loading.load(m, sm, SERIAL, "A3", s["id"], dry, preset_for=presets)
    assert presets.calls == [(fil["id"], "O1D", 0.4)]
    assert r["nozzle_mm"] == 0.4 and r["nozzle_assumed"] is True
    assert r["slot"]["ams_id"] == 0 and r["slot"]["tray_id"] == 2
    if not dry:
        assert r["confirmed"] is True and sm.get(f"spool/{s['id']}")["location"] == "Office H2D – AMS A3"


TWO_NOZZLES = copy.deepcopy(REPORT)
TWO_NOZZLES["device"] = {"nozzle": {"info": [{"id": 1, "diameter": "0.6"}, {"id": 0, "diameter": 0.4}]}}
TWO_NOZZLES["ams"]["ams"][0]["info"] = "1103"     # bits 8-11 = 1: unit A feeds extruder 1
TWO_NOZZLES["ams"]["ams"][1]["info"] = "0003"     # HT-A feeds extruder 0


@pytest.mark.parametrize("report", [TWO_NOZZLES])
def test_per_extruder_nozzle_follows_the_slots_unit(rig, sm, fil):
    m, printer, client = rig
    s = spool(sm, fil, "Rack 1")
    presets = FakePresets()
    a = loading.load(m, sm, SERIAL, "A2", s["id"], True, preset_for=presets)
    ht = loading.load(m, sm, SERIAL, "HT-A", s["id"], True, preset_for=presets)
    ext = loading.load(m, sm, SERIAL, "Ext-L", s["id"], True, preset_for=presets)   # unit unknown: nozzle id 0
    assert [c[2] for c in presets.calls] == [0.6, 0.4, 0.4]
    assert not (a["nozzle_assumed"] or ht["nozzle_assumed"] or ext["nozzle_assumed"])


def test_no_unit_info_uses_nozzle_0(rig, sm, fil):
    m, printer, client = rig
    printer.push({"device": {"nozzle": {"info": [{"id": 1, "diameter": 0.8}, {"id": 0, "diameter": "0.2"}]}}})
    s = spool(sm, fil, "Rack 1")
    presets = FakePresets()
    r = loading.load(m, sm, SERIAL, "A2", s["id"], True, preset_for=presets)
    assert presets.calls[0][2] == 0.2 and r["nozzle_assumed"] is False


@pytest.mark.parametrize("dry", [False, True])
def test_active_slot_refused_mid_print(rig, sm, fil, dry):
    """the slot that feeds the running print is refused with SlotInUse (API: slot_in_use)."""
    m, printer, client = rig
    printer.push({"gcode_state": "RUNNING", "ams": {"tray_now": "1"}})      # legacy 1 = AMS 0 tray 1 = A2
    assert m.wait_report(SERIAL, lambda r: r.get("gcode_state") == "RUNNING", 2)
    s = spool(sm, fil, "Rack 1")
    with pytest.raises(loading.SlotInUse, match="A2"):
        loading.load(m, sm, SERIAL, "A2", s["id"], dry, preset_for=FakePresets())
    assert settings(client) == [] and sm.get(f"spool/{s['id']}")["location"] == "Rack 1"


def test_active_slot_by_extruder_snow_refused_mid_print(rig, sm, fil):
    m, printer, client = rig
    printer.push({"gcode_state": "RUNNING", "ams": {"tray_now": "255"},
                  "device": {"extruder": {"info": [{"id": 0, "snow": 0xFFFF}, {"id": 1, "snow": (128 << 8) | 0}]}}})
    assert m.wait_report(SERIAL, lambda r: r.get("gcode_state") == "RUNNING", 2)
    s = spool(sm, fil, "Rack 1")
    with pytest.raises(loading.SlotInUse):
        loading.load(m, sm, SERIAL, "HT-A", s["id"], False, preset_for=FakePresets())
    assert settings(client) == []


def test_mid_print_load_into_another_slot_goes_through(rig, sm, fil):
    """a print does not block a load into a slot it is not feeding (the scanner's behaviour)."""
    m, printer, client = rig
    # printing from A1 (the H2D has two nozzles and no snow here: the job's mapping names its slots, )
    printer.push({"gcode_state": "RUNNING", "ams": {"tray_now": "0"}, "mapping": [0]})
    assert m.wait_report(SERIAL, lambda r: r.get("gcode_state") == "RUNNING", 2)
    s = spool(sm, fil, "Rack 1")
    r = loading.load(m, sm, SERIAL, "A2", s["id"], False, preset_for=FakePresets())
    assert len(settings(client)) == 1 and int(settings(client)[0]["tray_id"]) == 1
    assert r["spool"]["location"] == LOC_A2


def test_dual_nozzle_without_snow_refuses_every_slot_of_the_job_mapping(rig, sm, fil):
    """on a model with two nozzles and no `snow`, tray_now shows one nozzle only; every slot in the
    running job's mapping is in use (HT-A here, on the other nozzle), a slot outside it is still free."""
    m, printer, client = rig
    printer.push({"gcode_state": "RUNNING", "ams": {"tray_now": "0"}, "mapping": [0, 128]})   # A1 + HT-A
    assert m.wait_report(SERIAL, lambda r: r.get("mapping") == [0, 128], 2)
    s = spool(sm, fil, "Rack 1")
    with pytest.raises(loading.SlotInUse, match="HT-A is used by the print"):
        loading.load(m, sm, SERIAL, "HT-A", s["id"], False, preset_for=FakePresets())
    assert settings(client) == []
    loading.load(m, sm, SERIAL, "A2", s["id"], True, preset_for=FakePresets())        # not in the mapping


def test_dual_nozzle_job_without_mapping_fails_closed(rig, sm, fil):
    m, printer, client = rig
    printer.push({"gcode_state": "RUNNING", "ams": {"tray_now": "0"}})
    assert m.wait_report(SERIAL, lambda r: r.get("gcode_state") == "RUNNING", 2)
    s = spool(sm, fil, "Rack 1")
    with pytest.raises(loading.SlotInUse, match="does not say yet"):
        loading.load(m, sm, SERIAL, "A2", s["id"], True, preset_for=FakePresets())


def pushalls(client):
    return sum(1 for _, b in client.published if b.get("pushing", {}).get("command") == "pushall")


def test_missing_mapping_asks_for_a_pushall_at_most_every_30_s(rig, sm, fil, monkeypatch):
    """A dual-nozzle job without a mapping: the refusal asks the printer for a full report (the mapping comes back
    with it) instead of refusing every load for the whole print; at most once per 30 s per printer."""
    m, printer, client = rig
    clock = [1000.0]
    monkeypatch.setattr(loading, "_clock", lambda: clock[0])
    monkeypatch.setattr(loading, "_PUSHALL_AT", {})
    printer.push({"gcode_state": "RUNNING", "ams": {"tray_now": "0"}})
    assert m.wait_report(SERIAL, lambda r: r.get("gcode_state") == "RUNNING", 2)
    s = spool(sm, fil, "Rack 1")
    before = pushalls(client)
    with pytest.raises(loading.SlotInUse, match="does not say yet"):
        loading.load(m, sm, SERIAL, "A2", s["id"], True, preset_for=FakePresets())
    assert pushalls(client) == before + 1
    clock[0] += 29
    with pytest.raises(loading.SlotInUse, match="does not say yet"):
        loading.load(m, sm, SERIAL, "A2", s["id"], True, preset_for=FakePresets())
    with pytest.raises(loading.SlotInUse, match="does not say yet"):
        loading.unload(m, sm, SERIAL, "A2", True)
    assert pushalls(client) == before + 1                                   # within 30 s: not again
    clock[0] += 2
    with pytest.raises(loading.SlotInUse, match="does not say yet"):
        loading.load(m, sm, SERIAL, "A2", s["id"], True, preset_for=FakePresets())
    assert pushalls(client) == before + 2


def test_a_feeding_slot_refusal_asks_for_no_pushall(rig, sm, fil, monkeypatch):
    m, printer, client = rig
    monkeypatch.setattr(loading, "_PUSHALL_AT", {})
    printer.push({"gcode_state": "RUNNING", "ams": {"tray_now": "1"}, "mapping": [1]})
    assert m.wait_report(SERIAL, lambda r: r.get("mapping") == [1], 2)
    s = spool(sm, fil, "Rack 1")
    before = pushalls(client)
    with pytest.raises(loading.SlotInUse, match="feeds the print"):
        loading.load(m, sm, SERIAL, "A2", s["id"], True, preset_for=FakePresets())
    assert pushalls(client) == before


def test_unknown_model_counts_as_multi_nozzle(rig, sm, fil):
    """for an unknown model: its nozzle count is not known, so without `snow` the job's mapping decides,
    and a job without a mapping refuses every slot, as on a dual-nozzle model."""
    m, printer, client = rig
    registry.upsert(Printer(SERIAL, NAME, "ZZ9", "10.0.0.5", "13572468", True))      # a code nobody knows
    printer.push({"gcode_state": "RUNNING", "ams": {"tray_now": "0"}})
    assert m.wait_report(SERIAL, lambda r: r.get("gcode_state") == "RUNNING", 2)
    now = m.wait_report(SERIAL, lambda r: True, 0)
    assert "does not say yet" in (loading.in_use(SERIAL, "ZZ9", now, 0, 1, "A2") or "")
    assert loading.in_use(SERIAL, "C12", now, 0, 1, "A2") is None                    # known single nozzle: per slot


@pytest.mark.parametrize("model", ["", "ZZ9", None])
def test_unknown_model_takes_the_nozzle_count_from_the_report(model):
    """a hand-added printer (model "") or an unknown code: the report's extruder list says how many
    nozzles it has; only when the report does not say either is it guarded as more than one."""
    one = {"gcode_state": "RUNNING", "ams": {"tray_now": "0"},
           "device": {"extruder": {"info": [{"id": 0, "temp": 0}]}}}
    two = {"gcode_state": "RUNNING", "ams": {"tray_now": "0"},
           "device": {"extruder": {"info": [{"id": 0, "temp": 0}, {"id": 1, "temp": 0}]}}}
    silent = {"gcode_state": "RUNNING", "ams": {"tray_now": "0"}}
    assert loading.in_use(SERIAL, model, one, 0, 1, "A2") is None
    assert "does not say yet" in loading.in_use(SERIAL, model, two, 0, 1, "A2")
    assert "does not say yet" in loading.in_use(SERIAL, model, silent, 0, 1, "A2")
    # a known model keeps its own count whatever the report shows
    assert "does not say yet" in loading.in_use(SERIAL, "O1D", one, 0, 1, "A2")


def test_single_nozzle_model_needs_no_mapping(rig, sm, fil):
    m, printer, client = rig
    registry.upsert(Printer(SERIAL, NAME, "C12", "10.0.0.5", "13572468", True))      # P1S: one nozzle
    printer.push({"gcode_state": "RUNNING", "ams": {"tray_now": "0"}})
    assert m.wait_report(SERIAL, lambda r: r.get("gcode_state") == "RUNNING", 2)
    s = spool(sm, fil, "Rack 1")
    assert loading.in_use(SERIAL, "C12", m.wait_report(SERIAL, lambda r: True, 0), 0, 1, "A2") is None
    with pytest.raises(loading.SlotInUse):
        loading.load(m, sm, SERIAL, "A1", s["id"], True, preset_for=FakePresets())


def test_unload_of_the_active_slot_is_refused_mid_print(rig, sm, fil):
    m, printer, client = rig
    printer.push({"gcode_state": "RUNNING", "ams": {"tray_now": "1"}})
    assert m.wait_report(SERIAL, lambda r: r.get("gcode_state") == "RUNNING", 2)
    s = spool(sm, fil, LOC_A2, prev="Rack 1")
    with pytest.raises(loading.SlotInUse):
        loading.unload(m, sm, SERIAL, "A2", False)
    assert sm.get(f"spool/{s['id']}")["location"] == LOC_A2


def test_offline_refuses(rig, sm, fil):
    m, printer, client = rig
    client.dropped()
    s = spool(sm, fil, "Rack 1")
    with pytest.raises(PrinterOffline):
        loading.load(m, sm, SERIAL, "A2", s["id"], False, preset_for=FakePresets())
    assert sm.get(f"spool/{s['id']}")["location"] == "Rack 1"


def test_not_found(rig, sm, fil):
    m, printer, client = rig
    s = spool(sm, fil, "Rack 1")
    with pytest.raises(UnknownPrinter):
        loading.load(m, sm, "NOPE", "A2", s["id"], False, preset_for=FakePresets())
    with pytest.raises(loading.NotFound):
        loading.load(m, sm, SERIAL, "Z9", s["id"], False, preset_for=FakePresets())
    with pytest.raises(loading.NotFound):
        loading.load(m, sm, SERIAL, "A2", 9999, False, preset_for=FakePresets())
    with pytest.raises(UnknownPrinter):
        loading.unload(m, sm, "NOPE", "A2", False)
    with pytest.raises(loading.NotFound):              # nothing in that slot
        loading.unload(m, sm, SERIAL, "A2", False)
    assert settings(client) == []


def test_previous_occupants_go_back(rig, sm, fil):
    m, printer, client = rig
    s = spool(sm, fil, "Rack 1")
    a = spool(sm, fil, LOC_A2, prev="Storage box 1")
    b = spool(sm, fil, LOC_A2)                        # no prev_location: placed by the placement rules
    b_goes = inventory.auto_place(sm, b, storage.current())[0]
    keep = spool(sm, fil, "Office H2D – AMS A1", prev="Rack 1")
    r = loading.load(m, sm, SERIAL, "A2", s["id"], False, preset_for=FakePresets())
    assert sm.get(f"spool/{a['id']}")["location"] == "Storage box 1"
    assert sm.get(f"spool/{b['id']}")["location"] == b_goes != "Sealed stock"     # an opened spool is not sealed stock
    assert prev(sm.get(f"spool/{a['id']}")) == ""
    assert sm.get(f"spool/{keep['id']}")["location"] == "Office H2D – AMS A1"
    assert [x["id"] for x in at(sm, LOC_A2)] == [s["id"]]
    assert sorted(x["id"] for x in r["moved_back"]) == sorted([a["id"], b["id"]])


def test_slot_to_slot_move_keeps_original_prev_location(rig, sm, fil):
    m, printer, client = rig
    s = spool(sm, fil, "Office H2D – AMS A1", prev="Rack 1")
    loading.load(m, sm, SERIAL, "A2", s["id"], False, preset_for=FakePresets())
    got = sm.get(f"spool/{s['id']}")
    assert got["location"] == LOC_A2 and prev(got) == "Rack 1"


def test_reload_same_spool_keeps_prev_location(rig, sm, fil):
    m, printer, client = rig
    s = spool(sm, fil, "Rack 1")
    loading.load(m, sm, SERIAL, "A2", s["id"], False, preset_for=FakePresets())
    loading.load(m, sm, SERIAL, "A2", s["id"], False, preset_for=FakePresets())
    got = sm.get(f"spool/{s['id']}")
    assert got["location"] == LOC_A2 and prev(got) == "Rack 1"


def test_unconfirmed_write_is_reported_not_raised(rig, sm, fil):
    m, printer, client = rig
    printer.frozen = True
    s = spool(sm, fil, "Rack 1")
    r = loading.load(m, sm, SERIAL, "A2", s["id"], False, preset_for=FakePresets())
    assert r["confirmed"] is False and r["problems"]
    assert sm.get(f"spool/{s['id']}")["location"] == LOC_A2


def test_refused_write_leaves_inventory_untouched(rig, sm, fil, spoolman_fake_store):
    m, printer, client = rig
    printer.refuse[(0, 1)] = {"result": "fail", "reason": "nope"}
    s = spool(sm, fil, "Rack 1")
    before = copy.deepcopy(spoolman_fake_store["spools"])
    with pytest.raises(loading.SlotWriteFailed):
        loading.load(m, sm, SERIAL, "A2", s["id"], False, preset_for=FakePresets())
    assert spoolman_fake_store["spools"] == before


def test_external_and_ht_slots(rig, sm, fil):
    m, printer, client = rig
    s1 = spool(sm, fil, "Rack 1")
    s2 = spool(sm, fil, "Rack 1")
    assert loading.load(m, sm, SERIAL, "Ext-L", s1["id"], False, preset_for=FakePresets())["confirmed"]
    assert loading.load(m, sm, SERIAL, "HT-A", s2["id"], False, preset_for=FakePresets())["confirmed"]
    # an external holder: tray_id = ams_id, slot_id 0 (P2, the H2D rule); an AMS HT slot as before
    assert [(w["ams_id"], w["tray_id"], w.get("slot_id")) for w in settings(client)] == [(254, 254, 0), (128, 0, None)]
    assert sm.get(f"spool/{s1['id']}")["location"] == "Office H2D – AMS Ext-L"
    assert sm.get(f"spool/{s2['id']}")["location"] == "Office H2D – AMS HT-A"


def test_calibrated_slot_map_address_is_used(rig, sm, fil):
    m, printer, client = rig
    ams.save_map(SERIAL, ams.SlotMap(slots={"A2": {"ams_id": 0, "tray_id": 2, "global_id": 2}},
                                     calibrated=True))
    s = spool(sm, fil, "Rack 1")
    r = loading.load(m, sm, SERIAL, "A2", s["id"], False, preset_for=FakePresets())
    (w,) = settings(client)
    assert (w["ams_id"], w["tray_id"]) == (0, 2) and r["confirmed"] is True


def test_concurrent_loads_into_one_slot(rig, sm, fil):
    m, printer, client = rig
    fils = [fil, sm.post("filament", {"name": "PLA Red", "vendor_id": fil["vendor"]["id"], "material": "PLA",
                                      "color_hex": "CC0000"})]
    spools = [spool(sm, f, "Rack 1") for f in fils]
    errors = []
    start = threading.Barrier(2)

    def go(sid):
        try:
            start.wait()
            loading.load(m, sm, SERIAL, "A2", sid, False, preset_for=FakePresets())
        except Exception as e:  # pragma: no cover - reported below
            errors.append(e)
    ts = [threading.Thread(target=go, args=(s["id"],)) for s in spools]
    for t in ts:
        t.start()
    for t in ts:
        t.join(15)
    assert not errors
    (winner,) = at(sm, LOC_A2)
    assert printer.tray(0, 1)["tray_color"] == winner["filament"]["color_hex"].upper() + "FF"
    loser = next(s for s in spools if s["id"] != winner["id"])
    assert sm.get(f"spool/{loser['id']}")["location"] == "Rack 1"


def test_unload_moves_spool_back_without_mqtt(rig, sm, fil):
    m, printer, client = rig
    s = spool(sm, fil, LOC_A2, prev="Storage box 1")
    n = len(client.published)
    r = loading.unload(m, sm, SERIAL, "A2", False)
    assert len(client.published) == n and printer.writes == []
    got = sm.get(f"spool/{s['id']}")
    assert got["location"] == "Storage box 1" and prev(got) == ""
    assert r["spool"]["id"] == s["id"] and r["spool"]["location"] == "Storage box 1"
    assert r["slot"]["label"] == "A2" and r["slot"]["location"] == LOC_A2 and r["preset"] is None


def test_unload_without_prev_is_placed_by_the_rules_and_dry_run(rig, sm, fil, spoolman_fake_store):
    m, printer, client = rig
    s = spool(sm, fil, LOC_A2)
    before = copy.deepcopy(spoolman_fake_store["spools"])
    r = loading.unload(m, sm, SERIAL, "A2", True)
    assert spoolman_fake_store["spools"] == before and r["spool"]["location"] == "Rack 1"
    loading.unload(m, sm, SERIAL, "A2", False)
    assert sm.get(f"spool/{s['id']}")["location"] == "Rack 1"


def test_unload_works_while_printer_offline_or_busy(rig, sm, fil):
    m, printer, client = rig
    printer.push({"gcode_state": "RUNNING"})
    s = spool(sm, fil, LOC_A2, prev="Rack 1")
    client.dropped()
    loading.unload(m, sm, SERIAL, "A2", False)
    assert sm.get(f"spool/{s['id']}")["location"] == "Rack 1"


def test_clear_forgets_the_spool_and_sends_nothing_to_the_printer(rig, sm, fil):
    m, printer, client = rig
    s = spool(sm, fil, LOC_A2, prev="Storage box 1")
    n = len(client.published)
    r = loading.clear(m, sm, SERIAL, "A2", False)
    assert len(client.published) == n and printer.writes == [] and r["printer_cleared"] is False
    got = sm.get(f"spool/{s['id']}")
    assert got["location"] == "Storage box 1" and prev(got) == ""
    assert r["moved_back"] == [{"id": s["id"], "location": "Storage box 1"}] and r["spool"]["id"] == s["id"]
    assert r["slot"]["label"] == "A2" and r["dry_run"] is False


def test_clear_of_a_slot_with_no_spool_is_not_an_error_and_dry_run_changes_nothing(rig, sm, fil, spoolman_fake_store):
    m, printer, client = rig
    r = loading.clear(m, sm, SERIAL, "A2", False)
    assert r["spool"] is None and r["moved_back"] == [] and r["printer_cleared"] is False
    s = spool(sm, fil, LOC_A2)
    before = copy.deepcopy(spoolman_fake_store["spools"])
    d = loading.clear(m, sm, SERIAL, "A2", True)
    assert spoolman_fake_store["spools"] == before and d["dry_run"] is True
    assert d["spool"]["location"] == "Rack 1" and d["moved_back"] == [{"id": s["id"], "location": "Rack 1"}]


def test_clear_view_is_the_kit_routes_answer(rig, sm, fil):
    m, printer, client = rig
    s = spool(sm, fil, LOC_A2, prev="Rack 1")
    v = loading.clear_view(loading.clear(m, sm, SERIAL, "A2", False), True)
    assert set(v) - {"event_id"} == {"slot", "spool", "moved_back", "waiting_ended", "printer_cleared", "dry_run", "text"}
    assert v["text"] == "The printer still shows the old filament for this slot until a spool is loaded."
    assert v["slot"] == "A2" and v["moved_back"] == "Rack 1" and v["waiting_ended"] is True
    assert v["spool"]["id"] == s["id"] and v["spool"]["location"] == "Rack 1" and v["spool"]["loaded"] is None
    e = loading.clear_view(loading.clear(m, sm, SERIAL, "A2", False), False)
    assert e["spool"] is None and e["moved_back"] is None and e["waiting_ended"] is False


def test_clear_of_the_slot_the_running_print_feeds_is_refused(rig, sm, fil, monkeypatch):
    m, printer, client = rig
    spool(sm, fil, LOC_A2)
    monkeypatch.setattr(loading, "in_use", lambda *a, **k: "A2 feeds the running print")
    with pytest.raises(loading.SlotInUse, match="clear it once"):
        loading.clear(m, sm, SERIAL, "A2", False)


# ---------------------------------------------------------------- I1: one writer per printer (load vs mapping)

from spoolwarden.bridge import mapping  # noqa: E402


class FakeFcntl:
    """flock semantics for one lock file, shared by every fd (the tests use one printer): `other` is what another
    process holds ('sh' / 'ex' / None)."""
    LOCK_SH, LOCK_EX, LOCK_NB, LOCK_UN = 1, 2, 4, 8

    def __init__(self):
        self.other = None
        self.mine: dict[int, int] = {}
        self.ops: list[int] = []

    def flock(self, fd, op):
        self.ops.append(op)
        if op & self.LOCK_UN:
            self.mine.pop(fd, None)
            return
        want_ex = bool(op & self.LOCK_EX)
        held = [m for f, m in self.mine.items() if f != fd] + ([self.LOCK_EX if self.other == 'ex' else self.LOCK_SH]
                                                                if self.other else [])
        if held and (want_ex or self.LOCK_EX in held):
            raise BlockingIOError("locked")
        self.mine[fd] = self.LOCK_EX if want_ex else self.LOCK_SH


def test_load_refused_while_a_mapping_job_runs(rig, sm, fil, monkeypatch):
    m, printer, c = rig
    s = spool(sm, fil, "Shelf 1")
    gate, started = threading.Event(), threading.Event()

    def st_run(manager, serial, on_step, should_stop=None):
        started.set()
        gate.wait(5)
        return slottest.SlotTestResult()
    monkeypatch.setattr(slottest, "run", st_run)
    mp = mapping.Mapper(m)
    mp.start(SERIAL)
    try:
        assert started.wait(5)
        with pytest.raises(mapping.AlreadyRunning):
            loading.load(m, sm, SERIAL, "A2", s["id"], False, preset_for=FakePresets())
        assert settings(c) == []
    finally:
        gate.set()
        mp.shutdown(5)


def test_mapping_refused_while_a_load_writes(rig, sm, fil, monkeypatch):
    m, printer, c = rig
    s = spool(sm, fil, "Shelf 1")
    in_write, gate = threading.Event(), threading.Event()
    real = m.set_slot

    def slow(*a, **k):
        in_write.set()
        gate.wait(5)
        return real(*a, **k)
    monkeypatch.setattr(m, "set_slot", slow)
    t = threading.Thread(target=loading.load, args=(m, sm, SERIAL, "A2", s["id"], False),
                         kwargs={"preset_for": FakePresets()})
    t.start()
    try:
        assert in_write.wait(5)
        with pytest.raises(mapping.AlreadyRunning) as e:
            mapping.Mapper(m).start(SERIAL)
        assert isinstance(e.value, mapping.LoadRunning) and "loaded" in e.value.message
    finally:
        gate.set()
        t.join(5)
    assert not mapping.Mapper(m).in_progress(SERIAL)


def test_two_loads_on_one_printer_do_not_refuse_each_other(rig, sm, fil):
    m, printer, c = rig
    a, b = spool(sm, fil, "Shelf 1"), spool(sm, fil, "Shelf 2")
    with mapping.load_guard(SERIAL):
        r = loading.load(m, sm, SERIAL, "A1", b["id"], False, preset_for=FakePresets())
    assert r["confirmed"] is True
    loading.load(m, sm, SERIAL, "A2", a["id"], False, preset_for=FakePresets())


def test_cross_process_load_takes_a_shared_lock(rig, sm, fil, monkeypatch):
    m, printer, c = rig
    fake = FakeFcntl()
    monkeypatch.setattr(mapping, "fcntl", fake)
    s = spool(sm, fil, "Shelf 1")
    loading.load(m, sm, SERIAL, "A2", s["id"], False, preset_for=FakePresets())
    assert fake.LOCK_SH | fake.LOCK_NB in fake.ops and fake.mine == {}
    fake.other = 'ex'                                    # `spoolwarden printer map` in another process
    with pytest.raises(mapping.AlreadyRunning):
        loading.load(m, sm, SERIAL, "A1", s["id"], False, preset_for=FakePresets())
    fake.other = 'sh'                                    # a load in another process: loads go on
    loading.load(m, sm, SERIAL, "A1", s["id"], False, preset_for=FakePresets())


def test_cross_process_mapping_refused_while_another_process_loads(rig, monkeypatch):
    m, printer, c = rig
    fake = FakeFcntl()
    monkeypatch.setattr(mapping, "fcntl", fake)
    fake.other = 'sh'
    with pytest.raises(mapping.AlreadyRunning):
        mapping.Mapper(m).start(SERIAL)
    assert printer.writes == []
    assert mapping.Mapper(m).in_progress(SERIAL) is False   # a load is not a mapping job


@pytest.mark.skipif(mapping.fcntl is None, reason="cross-process lock needs fcntl (Linux)")
def test_real_flock_load_refused_while_another_process_maps(rig, sm, fil, tmp_path):
    m, printer, c = rig
    import fcntl
    s = spool(sm, fil, "Shelf 1")
    d = tmp_path / "state" / "printers" / SERIAL
    d.mkdir(parents=True, exist_ok=True)
    with open(d / mapping.LOCK_FILE, "a") as other:
        fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(mapping.AlreadyRunning):
            loading.load(m, sm, SERIAL, "A2", s["id"], False, preset_for=FakePresets())
        fcntl.flock(other.fileno(), fcntl.LOCK_UN)
    assert settings(c) == []


@pytest.mark.skipif(mapping.fcntl is None, reason="cross-process lock needs fcntl (Linux)")
def test_real_flock_mapping_refused_while_another_process_loads(rig, tmp_path):
    m, printer, c = rig
    import fcntl
    d = tmp_path / "state" / "printers" / SERIAL
    d.mkdir(parents=True, exist_ok=True)
    with open(d / mapping.LOCK_FILE, "a") as other:
        fcntl.flock(other.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        with pytest.raises(mapping.AlreadyRunning):
            mapping.Mapper(m).start(SERIAL)
        assert mapping.Mapper(m).in_progress(SERIAL) is False
        fcntl.flock(other.fileno(), fcntl.LOCK_UN)


def test_calibrated_external_missing_from_the_report_keeps_kind_ext(rig):
    """P3 (P2 review minor): a calibrated map's external holder the live report does not list (no vir_slot entry
    right now) is still addressed as an external of the model, never as an AMS slot."""
    ams.save_map(SERIAL, ams.SlotMap(slots={"Ext-R": {"ams_id": 255, "tray_id": 0, "global_id": 255}},
                                     calibrated=True))
    assert loading._address(SERIAL, {"ams": {"ams": []}}, "Ext-R") == (255, 0, "ext", None)
    ams.save_map(SERIAL, ams.SlotMap(slots={"A9": {"ams_id": 9, "tray_id": 0, "global_id": 36}}, calibrated=True))
    assert loading._address(SERIAL, {"ams": {"ams": []}}, "A9") == (9, 0, None, None)


# ---------------------------------------------------------------- events

@pytest.fixture
def evstore(tmp_path):
    from spoolwarden import event_sink
    from spoolwarden.events import EventStore
    s = EventStore(tmp_path / "state" / "events")
    event_sink.set_sink(event_sink.StoreSink(s))
    yield s
    event_sink.set_sink(None)


def test_a_load_writes_spool_loaded_and_the_spool_it_displaced_spool_unloaded_in_one_batch(rig, sm, fil, evstore):
    m, printer, client = rig
    old = spool(sm, fil, LOC_A2, prev="Rack 1")
    new = spool(sm, fil, "Rack 1")
    loading.load(m, sm, SERIAL, "A2", new["id"], False, preset_for=FakePresets())
    es = evstore.read()["events"]
    assert [(e["kind"], e["subject"]["id"]) for e in es] == [("spool.unloaded", str(old["id"])),
                                                              ("spool.loaded", str(new["id"]))]
    assert es[0]["data"]["before_location"] == LOC_A2 and es[0]["data"]["after_location"] == "Rack 1"
    assert es[1]["data"]["before_location"] == "Rack 1" and es[1]["data"]["after_location"] == LOC_A2
    assert es[1]["data"]["after_slot"] == "A2"
    assert es[0]["data"]["batch"] == es[1]["data"]["batch"] and es[0]["data"]["batch"]


def test_a_dry_load_and_an_unload_preview_write_no_event(rig, sm, fil, evstore):
    m, printer, client = rig
    s = spool(sm, fil, "Rack 1")
    loading.load(m, sm, SERIAL, "A2", s["id"], True, preset_for=FakePresets())
    spool(sm, fil, LOC_A2, prev="Rack 1")
    loading.unload(m, sm, SERIAL, "A2", True)
    assert evstore.read()["events"] == []


def test_an_unload_writes_spool_unloaded(rig, sm, fil, evstore):
    m, printer, client = rig
    s = spool(sm, fil, LOC_A2, prev="Rack 1")
    loading.unload(m, sm, SERIAL, "A2", False)
    (e,) = evstore.read()["events"]
    assert e["kind"] == "spool.unloaded" and e["subject"]["id"] == str(s["id"])
    assert e["data"]["before_location"] == LOC_A2 and e["data"]["after_location"] == "Rack 1" and e["data"]["batch"]


# ---------- checked out (prev_location with `since`), the one send-back ----------

SINCE = "2026-11-20T10:00:00Z"


def test_a_load_records_the_home_and_the_time_and_the_spool_is_checked_out(rig, sm, fil):
    m, printer, client = rig
    s = spool(sm, fil, "Rack 1")
    loading.load(m, sm, SERIAL, "A2", s["id"], False, preset_for=FakePresets())
    got = sm.get(f"spool/{s['id']}")
    home, since = inventory.prev_entry(got)
    assert home == "Rack 1" and since and since.endswith("Z")
    v = inventory.spool_view(got)
    assert (v["checked_out"], v["home"], v["checked_out_since"]) == (True, "Rack 1", since)
    assert [r["id"] for r in inventory.search(sm, "", False, "checked_out")] == [s["id"]]


def test_a_slot_to_slot_move_keeps_the_home_and_the_time(rig, sm, fil):
    m, printer, client = rig
    s = spool(sm, fil, "Office H2D \u2013 AMS A1", prev=None)
    sm.patch(f"spool/{s['id']}", {"extra": {**inventory.prev_extra("Rack 1", SINCE)}})
    loading.load(m, sm, SERIAL, "A2", s["id"], False, preset_for=FakePresets())
    got = sm.get(f"spool/{s['id']}")
    assert got["location"] == LOC_A2 and inventory.prev_entry(got) == ("Rack 1", SINCE)


def test_an_older_prev_location_without_since_reads_and_shows_no_time(rig, sm, fil):
    """Prove-first 3: both forms are read by the loader and the view; the older (plain) form moves on unchanged."""
    m, printer, client = rig
    old = spool(sm, fil, "Office H2D \u2013 AMS A1", prev="Rack 1")                  # the plain text, as older Hubs wrote it
    new = spool(sm, fil, "Office H2D \u2013 AMS A3")
    sm.patch(f"spool/{new['id']}", {"extra": {**inventory.prev_extra("Rack 2", SINCE)}})
    assert loading.prev_location(sm.get(f"spool/{old['id']}")) == "Rack 1"
    assert loading.prev_location(sm.get(f"spool/{new['id']}")) == "Rack 2"
    vo = inventory.spool_view(sm.get(f"spool/{old['id']}"))
    assert (vo["checked_out"], vo["home"], vo["checked_out_since"]) == (True, "Rack 1", None)
    assert inventory.spool_view(sm.get(f"spool/{new['id']}"))["checked_out_since"] == SINCE
    loading.load(m, sm, SERIAL, "A2", old["id"], False, preset_for=FakePresets())    # the older entry moves slot to slot
    got = sm.get(f"spool/{old['id']}")
    assert inventory.prev_entry(got) == ("Rack 1", None) and json.loads(got["extra"]["prev_location"]) == "Rack 1"
    loading.unload(m, sm, SERIAL, "A2", False)
    assert sm.get(f"spool/{old['id']}")["location"] == "Rack 1"


def test_unload_and_clear_send_a_spool_home_and_it_is_no_longer_checked_out(rig, sm, fil):
    m, printer, client = rig
    a = spool(sm, fil, "Rack 1")
    loading.load(m, sm, SERIAL, "A2", a["id"], False, preset_for=FakePresets())
    loading.unload(m, sm, SERIAL, "A2", False)
    got = sm.get(f"spool/{a['id']}")
    assert got["location"] == "Rack 1" and prev(got) == "" and inventory.spool_view(got)["checked_out"] is False
    loading.load(m, sm, SERIAL, "A2", a["id"], False, preset_for=FakePresets())
    loading.clear(m, sm, SERIAL, "A2", False)
    got = sm.get(f"spool/{a['id']}")
    assert got["location"] == "Rack 1" and prev(got) == "" and inventory.spool_view(got)["home"] is None


def test_a_spool_with_no_home_is_placed_by_the_rules_not_put_in_sealed_stock(rig, sm, fil):
    m, printer, client = rig
    s = spool(sm, fil, LOC_A2)                                # in the slot, no home recorded
    goes = inventory.auto_place(sm, s, storage.current())[0]
    r = loading.unload(m, sm, SERIAL, "A2", False)
    assert r["moved_back"] == [{"id": s["id"], "location": goes}] and goes != "Sealed stock"
    assert sm.get(f"spool/{s['id']}")["location"] == goes


def test_a_replacing_load_sends_the_old_spool_to_its_home(rig, sm, fil):
    m, printer, client = rig
    a = spool(sm, fil, "Rack 1")
    b = spool(sm, fil, "Rack 2")
    loading.load(m, sm, SERIAL, "A2", a["id"], False, preset_for=FakePresets())
    r = loading.load(m, sm, SERIAL, "A2", b["id"], False, preset_for=FakePresets())
    assert r["moved_back"] == [{"id": a["id"], "location": "Rack 1"}]
    assert inventory.spool_view(sm.get(f"spool/{a['id']}"))["checked_out"] is False
    assert inventory.spool_view(sm.get(f"spool/{b['id']}"))["home"] == "Rack 2"


def test_return_sends_a_spool_taken_out_by_hand_home_and_empties_the_hub_record(rig, sm, fil):
    m, printer, client = rig
    s = spool(sm, fil, "Rack 1")
    loading.load(m, sm, SERIAL, "A2", s["id"], False, preset_for=FakePresets())
    sent = len(settings(client))
    r = inventory.return_spool(sm, s["id"], grams=640)
    assert r["spool"]["location"] == "Rack 1" and r["view"]["checked_out"] is False
    assert r["before"]["loaded"]["slot"] == "A2" and r["view"]["loaded"] is None
    assert at(sm, LOC_A2) == [] and prev(sm.get(f"spool/{s['id']}")) == ""
    assert len(settings(client)) == sent                      # Bambu Lab: the Hub's record only, no slot write sent
    with pytest.raises(inventory.NotCheckedOut, match="not checked out"):
        inventory.return_spool(sm, s["id"])


@pytest.fixture
def nowhere(monkeypatch):
    """The placement rules have no place for a spool (every container taken)."""
    def full(*a, **kw):
        raise inv_mutations.placement.NoFreeContainer("every Storage box is taken")
    monkeypatch.setattr(inv_mutations.placement, "place", full)


def _unplaced(sm, s):
    got = sm.get(f"spool/{s['id']}")
    return (got.get("location") or "") == "" and prev(got) == "" and inventory.prev_entry(got) == ("", None)


def test_unload_of_a_spool_with_no_home_when_the_rules_place_it_nowhere_does_not_fail(rig, sm, fil, evstore, nowhere):
    m, printer, client = rig
    s = spool(sm, fil, LOC_A2)
    r = loading.unload(m, sm, SERIAL, "A2", False)
    assert r["moved_back"] == [{"id": s["id"], "location": ""}] and _unplaced(sm, s)
    d = next(e for e in evstore.read()["events"] if e["kind"] == "spool.unloaded")["data"]
    assert "after_location" not in d and d["before_slot"] == "A2"


def test_clear_of_a_spool_with_no_home_when_the_rules_place_it_nowhere_does_not_fail(rig, sm, fil, evstore, nowhere):
    m, printer, client = rig
    s = spool(sm, fil, LOC_A2)
    r = loading.clear(m, sm, SERIAL, "A2", False)
    assert r["moved_back"] == [{"id": s["id"], "location": ""}] and _unplaced(sm, s)
    assert "after_location" not in next(e for e in evstore.read()["events"] if e["kind"] == "slot.cleared")["data"]


def test_a_replacing_load_over_a_spool_with_no_home_when_the_rules_place_it_nowhere_still_loads(rig, sm, fil, nowhere):
    m, printer, client = rig
    old = spool(sm, fil, LOC_A2)
    new = spool(sm, fil, "Rack 2")
    r = loading.load(m, sm, SERIAL, "A2", new["id"], False, preset_for=FakePresets())
    assert r["moved_back"] == [{"id": old["id"], "location": ""}] and _unplaced(sm, old)
    assert sm.get(f"spool/{new['id']}")["location"] == LOC_A2


def test_a_spool_loaded_from_no_place_is_checked_out_and_unload_and_clear_send_it_back_by_the_rules(rig, sm, fil):
    m, printer, client = rig
    a = spool(sm, fil, "")
    loading.load(m, sm, SERIAL, "A2", a["id"], False, preset_for=FakePresets())
    got = sm.get(f"spool/{a['id']}")
    v = inventory.spool_view(got)
    assert got["location"] == LOC_A2 and v["checked_out"] is True and v["home"] is None and v["checked_out_since"]
    assert [x["id"] for x in inventory.search(sm, "", False, "checked_out")] == [a["id"]]
    assert inventory.filter_counts(sm)["checked_out"] == 1
    goes = inventory.auto_place(sm, got, storage.current())[0]
    r = loading.unload(m, sm, SERIAL, "A2", False)
    assert r["moved_back"] == [{"id": a["id"], "location": goes}]
    got = sm.get(f"spool/{a['id']}")
    assert got["location"] == goes and inventory.spool_view(got)["checked_out"] is False
    loading.load(m, sm, SERIAL, "A2", a["id"], False, preset_for=FakePresets())
    assert inventory.spool_view(sm.get(f"spool/{a['id']}"))["checked_out"] is True
    r = loading.clear(m, sm, SERIAL, "A2", False)
    assert r["moved_back"][0]["location"] == goes
    assert inventory.spool_view(sm.get(f"spool/{a['id']}"))["checked_out"] is False


def test_return_of_a_spool_loaded_from_no_place_places_it_by_the_rules(rig, sm, fil, evstore):
    m, printer, client = rig
    a = spool(sm, fil, "")
    loading.load(m, sm, SERIAL, "A2", a["id"], False, preset_for=FakePresets())
    goes = inventory.auto_place(sm, sm.get(f"spool/{a['id']}"), storage.current())[0]
    r = inventory.return_spool(sm, a["id"])
    assert r["spool"]["location"] == goes and r["event"]["data"]["after_location"] == goes
    assert inventory.spool_view(sm.get(f"spool/{a['id']}"))["checked_out"] is False


def test_a_replacing_load_over_a_spool_loaded_from_no_place_sends_it_back_by_the_rules(rig, sm, fil):
    m, printer, client = rig
    a = spool(sm, fil, "")
    b = spool(sm, fil, "Rack 2")
    loading.load(m, sm, SERIAL, "A2", a["id"], False, preset_for=FakePresets())
    goes = inventory.auto_place(sm, sm.get(f"spool/{a['id']}"), storage.current())[0]
    r = loading.load(m, sm, SERIAL, "A2", b["id"], False, preset_for=FakePresets())
    assert r["moved_back"] == [{"id": a["id"], "location": goes}]
