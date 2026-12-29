"""Spool Sync 2.0 against a stub `orca` module (run with any Python 3.12: `python -m pytest integrations/orca-spool-sync`)."""
import importlib.util
import sys
import types
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1] / "spool_sync.py"


class Preset:
    def __init__(self, name, vendor, ftype, user=False, notes=""):
        self.name, self.is_default, self.is_visible, self.is_compatible = name, False, True, True
        self._cfg = {"filament_vendor": f'"{vendor}"', "filament_type": f'"{ftype}"', "filament_notes": notes}
        self._user = user

    def label(self):
        return self.name

    def config_value(self, k):
        return self._cfg.get(k)

    def is_user(self):
        return self._user


class Printer:
    def config_value(self, k):
        return {"host_type": "moonraker", "print_host": "printer.home.arpa"}.get(k)


class Bundle:
    def __init__(self, presets, slots):
        self.presets, self.slots = {p.name: p for p in presets}, slots
        self.filaments = types.SimpleNamespace(preset_names=lambda: list(self.presets),
                                               find_preset=lambda n: self.presets.get(n))

    def current_printer_preset(self):
        return Printer()

    def current_filament_preset_names(self):
        return list(self.slots)


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    orca = types.ModuleType("orca")
    orca.selected = []
    orca.in_callback = True  # Orca 2.5.4 gives the storage folder only inside a plugin callback

    def storage():
        if not orca.in_callback:
            raise RuntimeError("plugin.storage() must be called from a plugin callback")
        return str(tmp_path)
    orca.host = types.SimpleNamespace(
        preset_bundle=lambda: orca.bundle,
        preset=types.SimpleNamespace(filament=types.SimpleNamespace(
            begin_update=lambda slot, name: orca.selected.append((slot, name)))),
        plugin=types.SimpleNamespace(storage=storage),
        ui=None)
    orca.pages = types.SimpleNamespace(PagesPluginCapabilityBase=object)
    orca.script = types.SimpleNamespace(ScriptPluginCapabilityBase=object)
    orca.plugin = lambda cls: cls
    orca.base = object
    monkeypatch.setitem(sys.modules, "orca", orca)
    spec = importlib.util.spec_from_file_location("spool_sync", PLUGIN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.orca_stub = orca
    return mod


SPOOLS = {
    3: {"id": 3, "filament": {"id": 31, "name": "PLA+ Grey", "material": "PLA", "color_hex": "8a8c8e",
                              "vendor": {"name": "SUNLU"}}},
    9: {"id": 9, "filament": {"id": 91, "name": "PETG Basic", "material": "PETG", "color_hex": "ff0000",
                              "vendor": {"name": "Bambu Lab"}}},
}
PRESETS = [Preset("SUNLU PLA+ @M1D", "SUNLU", "PLA", user=True), Preset("Generic PETG", "Generic", "PETG"),
           Preset("Bambu PETG Basic @M1D", "Bambu Lab", "PETG", user=True),
           Preset("Published PETG @M1D", "Other", "PETG", user=True)]


def fake_http(lanes=None, active=None):
    def http_json(url, body=None):
        if "namespace=lane_data" in url:
            if lanes is None:
                import urllib.error
                raise urllib.error.HTTPError(url, 404, "nope", {}, None)
            return {"result": {"value": lanes}}
        if url.endswith("/server/spoolman/spool_id"):
            return {"result": {"spool_id": active}}
        if url.endswith("/server/spoolman/proxy"):
            sid = int(body["path"].rsplit("/", 1)[1])
            return {"result": {"response": SPOOLS[sid]}}
        raise AssertionError(url)
    return http_json


def test_multi_slot_from_lane_data(plugin, monkeypatch):
    plugin.orca_stub.bundle = Bundle(PRESETS, ["a", "b", "c"])
    lanes = {"lane0": {"lane": "0", "spool_id": 3}, "lane1": {"lane": "1", "spool_id": None},
             "lane2": {"lane": "2", "spool_id": 9}, "lane9": {"lane": "9", "spool_id": 3}}
    monkeypatch.setattr(plugin, "http_json", fake_http(lanes))
    ok, text = plugin.run_sync()
    assert ok, text
    assert plugin.orca_stub.selected == [(1, "SUNLU PLA+ @M1D"), (3, "Bambu PETG Basic @M1D")]
    assert "Slot 2: no spool" in text


def test_published_preset_wins_when_orca_has_it(plugin, monkeypatch):
    plugin.orca_stub.bundle = Bundle(PRESETS, ["a", "b"])
    lanes = {"lane1": {"lane": "1", "spool_id": 9, "preset": "Published PETG @M1D"},
             "lane0": {"lane": "0", "spool_id": 3, "preset": "Not In Orca"}}
    monkeypatch.setattr(plugin, "http_json", fake_http(lanes))
    ok, text = plugin.run_sync()
    assert ok, text
    assert dict(plugin.orca_stub.selected) == {1: "SUNLU PLA+ @M1D", 2: "Published PETG @M1D"}


def test_single_falls_back_to_active_spool(plugin, monkeypatch):
    plugin.orca_stub.bundle = Bundle(PRESETS, ["a"])
    monkeypatch.setattr(plugin, "http_json", fake_http(None, active=3))
    ok, text = plugin.run_sync()
    assert ok and plugin.orca_stub.selected == [(1, "SUNLU PLA+ @M1D")]


def test_no_spool_anywhere(plugin, monkeypatch):
    plugin.orca_stub.bundle = Bundle(PRESETS, ["a"])
    monkeypatch.setattr(plugin, "http_json", fake_http(None, active=None))
    ok, text = plugin.run_sync()
    assert not ok and "No active spool" in text


def test_the_plugin_registers_outside_a_callback_and_asks_for_the_printers_host(plugin):
    orca = plugin.orca_stub
    orca.bundle, orca.in_callback = Bundle(PRESETS, ["a"]), False      # Orca registers a plugin outside any callback
    asked, registered = [], []
    orca.request_permissions = lambda **kw: asked.append(kw)
    orca.register_capability = registered.append
    plugin.SpoolSync().register_capabilities()
    assert asked == [{"network": ["http://printer.home.arpa"], "threading": True}]
    assert len(registered) == 2


class HostPrinter(Printer):
    def __init__(self, host_type):
        self.host_type = host_type

    def config_value(self, k):
        return {"host_type": self.host_type, "print_host": "printer.home.arpa"}.get(k)


def test_orcas_default_host_type_is_taken_when_the_host_answers_as_moonraker(plugin, monkeypatch):
    bundle = plugin.orca_stub.bundle = Bundle(PRESETS, ["a"])
    bundle.current_printer_preset = lambda: HostPrinter("octoprint")
    answers = fake_http(None, active=3)
    monkeypatch.setattr(plugin, "http_json", lambda url, body=None: {"result": {"klippy_state": "ready"}}
                        if url.endswith("/server/info") else answers(url, body))
    ok, text = plugin.run_sync()
    assert ok, text
    assert plugin.orca_stub.selected == [(1, "SUNLU PLA+ @M1D")]


@pytest.mark.parametrize("host_type", ["octoprint", "prusalink"])
def test_another_kind_of_host_is_refused_naming_the_entry_to_choose(plugin, monkeypatch, host_type):
    bundle = plugin.orca_stub.bundle = Bundle(PRESETS, ["a"])
    bundle.current_printer_preset = lambda: HostPrinter(host_type)

    def no_moonraker(url, body=None):
        import urllib.error
        raise urllib.error.HTTPError(url, 404, "nope", {}, None)
    monkeypatch.setattr(plugin, "http_json", no_moonraker)
    for ok, text in (plugin.run_sync(), (False, plugin.loaded_spool()[1])):
        assert not ok and "Moonraker (Klipper)" in text, text
    assert plugin.orca_stub.selected == []


@pytest.mark.parametrize("wrapped", [False, True], ids=["address", "connection"])
@pytest.mark.parametrize("host_type", ["octoprint", "moonraker"])
def test_a_printer_orca_has_not_allowed_says_how_to_allow_it(plugin, monkeypatch, host_type, wrapped):
    bundle = plugin.orca_stub.bundle = Bundle(PRESETS, ["a"])
    bundle.current_printer_preset = lambda: HostPrinter(host_type)

    def refused(request, timeout):
        error = PermissionError("Plugin attempted audited operation")
        raise plugin.urllib.error.URLError(error) if wrapped else error
    monkeypatch.setattr(plugin.urllib.request, "urlopen", refused)
    for ok, text in (plugin.run_sync(), (False, plugin.loaded_spool()[1])):
        assert not ok and text == "Orca has not allowed this printer: restart Orca with it chosen, and allow it once", text
    assert plugin.orca_stub.selected == []


@pytest.mark.parametrize("host_type", ["octoprint", "moonraker"])
def test_a_firewall_that_blocks_orca_is_not_orcas_question(plugin, monkeypatch, host_type):
    bundle = plugin.orca_stub.bundle = Bundle(PRESETS, ["a"])
    bundle.current_printer_preset = lambda: HostPrinter(host_type)

    def blocked(request, timeout):    # as Windows says it: an error number, wrapped by urllib
        raise plugin.urllib.error.URLError(PermissionError(13, "access to the socket is forbidden"))
    monkeypatch.setattr(plugin.urllib.request, "urlopen", blocked)
    for ok, text in (plugin.run_sync(), (False, plugin.loaded_spool()[1])):
        assert not ok and "access to the socket is forbidden" in text and "allow" not in text, text


def test_a_second_sync_is_refused_while_one_runs(plugin, monkeypatch):
    plugin.orca_stub.bundle = Bundle(PRESETS, ["a"])
    monkeypatch.setattr(plugin, "http_json", fake_http(None, active=3))
    assert plugin._sync_lock.acquire(blocking=False)
    try:
        assert plugin.run_sync() == (False, "A sync is already running")
    finally:
        plugin._sync_lock.release()
    assert plugin.orca_stub.selected == []
    assert plugin.run_sync()[0]      # and the lock was not left held by the refused call


def test_lanes_that_fit_no_slot_say_so(plugin, monkeypatch):
    plugin.orca_stub.bundle = Bundle(PRESETS, ["a"])
    monkeypatch.setattr(plugin, "http_json", fake_http({"lane5": {"lane": "5", "spool_id": 3}}))
    ok, text = plugin.run_sync()
    assert not ok and "lists no slot" in text and plugin.orca_stub.selected == []


def test_an_unexpected_error_comes_back_as_text_not_a_raise(plugin, monkeypatch):
    plugin.orca_stub.bundle = Bundle(PRESETS, ["a"])

    def boom(url, body=None):
        raise RuntimeError("moonraker fell over")
    monkeypatch.setattr(plugin, "http_json", boom)
    assert plugin.run_sync() == (False, "RuntimeError: moonraker fell over")
    assert plugin._sync_lock.acquire(blocking=False)      # released on the error path
    plugin._sync_lock.release()


def test_a_remembered_pick_beats_the_ranking(plugin, monkeypatch, tmp_path):
    plugin.orca_stub.bundle = Bundle(PRESETS, ["a"])
    (tmp_path / "picks.json").write_text('{"91": "Generic PETG"}')
    monkeypatch.setattr(plugin, "http_json", fake_http(None, active=9))
    ok, text = plugin.run_sync()
    assert ok and plugin.orca_stub.selected == [(1, "Generic PETG")] and "remembered pick" in text


def test_a_remembered_pick_for_a_preset_that_is_gone_is_ignored(plugin, monkeypatch, tmp_path):
    plugin.orca_stub.bundle = Bundle(PRESETS, ["a"])
    (tmp_path / "picks.json").write_text('{"91": "Deleted Preset"}')
    monkeypatch.setattr(plugin, "http_json", fake_http(None, active=9))
    ok, text = plugin.run_sync()
    assert ok and plugin.orca_stub.selected == [(1, "Bambu PETG Basic @M1D")]


@pytest.mark.parametrize("content", ["{not json", "[1, 2", ""])
def test_a_corrupt_picks_file_is_treated_as_no_picks(plugin, monkeypatch, tmp_path, content):
    plugin.orca_stub.bundle = Bundle(PRESETS, ["a"])
    (tmp_path / "picks.json").write_text(content)
    assert plugin.load_picks() == {}
    monkeypatch.setattr(plugin, "http_json", fake_http(None, active=3))
    ok, text = plugin.run_sync()
    assert ok and plugin.orca_stub.selected == [(1, "SUNLU PLA+ @M1D")]


def test_a_tie_keeps_the_current_preset_and_remembers_it(plugin, monkeypatch, tmp_path):
    twins = [Preset("SUNLU PLA A", "SUNLU", "PLA"), Preset("SUNLU PLA B", "SUNLU", "PLA")]
    plugin.orca_stub.bundle = Bundle(twins, ["SUNLU PLA B"])
    monkeypatch.setattr(plugin, "http_json", fake_http(None, active=3))
    ok, text = plugin.run_sync()
    assert ok and "kept" in text and plugin.orca_stub.selected == [(1, "SUNLU PLA B")]
    assert plugin.load_picks() == {"31": "SUNLU PLA B"}


def test_a_tie_with_no_current_choice_names_the_candidates(plugin, monkeypatch, tmp_path):
    twins = [Preset("SUNLU PLA A", "SUNLU", "PLA"), Preset("SUNLU PLA B", "SUNLU", "PLA")]
    plugin.orca_stub.bundle = Bundle(twins, ["something else"])
    monkeypatch.setattr(plugin, "http_json", fake_http(None, active=3))
    ok, text = plugin.run_sync()
    assert not ok and "2 presets match equally" in text and "SUNLU PLA A, SUNLU PLA B" in text
    assert plugin.orca_stub.selected == [] and plugin.load_picks() == {}


def test_no_compatible_preset_for_the_material_is_a_reported_failure(plugin, monkeypatch):
    plugin.orca_stub.bundle = Bundle([Preset("Only ABS", "X", "ABS")], ["a"])
    monkeypatch.setattr(plugin, "http_json", fake_http(None, active=3))
    ok, text = plugin.run_sync()
    assert not ok and "no compatible PLA filament preset" in text and plugin.orca_stub.selected == []


def test_two_presets_listing_the_filament_id_are_scored_among_themselves(plugin):
    def p(name, ids, user=False):
        return {"name": name, "label": name, "type": "PLA", "vendor": "Acme", "is_user": user, "inventory_ids": ids}
    spool = {"filament_id": 5, "material": "PLA", "vendor": "Acme", "name": "Silk"}
    presets = [p("Acme PLA Silk", {5}), p("Acme PLA", {5}), p("Acme PLA Silk tuned", set(), user=True)]
    # the unlisted user preset scores 4.5 over everything; the pick is still one that lists id 5
    assert plugin.choose(presets, spool, None, None)[0] == "Acme PLA Silk"


def test_remembered_pick_outside_listed_presets_does_not_beat_listed_ids(plugin):
    def p(name, ids):
        return {"name": name, "label": name, "type": "PLA", "vendor": "Acme", "is_user": False, "inventory_ids": ids}
    spool = {"filament_id": 5, "material": "PLA", "vendor": "Acme", "name": "Silk"}
    presets = [p("Acme PLA Silk", {5}), p("Acme PLA", {5}), p("Unlisted Pick", set())]
    assert plugin.choose(presets, spool, None, "Unlisted Pick")[0] == "Acme PLA Silk"


@pytest.mark.parametrize("line", ["Inventory filament ids: 31, 40", "Spoolman filament ids: 31, 40",
                                  "Inventory filament id: 31", "other text\nSpoolman filament ids: 5, 31\nmore"])
def test_the_notes_line_is_read_in_both_spellings(plugin, line):
    assert 31 in plugin.inventory_ids(line)


def test_notes_without_the_line_or_with_another_label_list_no_ids(plugin):
    assert plugin.inventory_ids("") == set() and plugin.inventory_ids(None) == set()
    assert plugin.inventory_ids("Stock filament ids: 31") == set()
    assert plugin.inventory_ids("Inventory filament ids: 1, 13, 14") == {1, 13, 14}


@pytest.mark.parametrize("line", ["Inventory filament ids: 91", "Spoolman filament ids: 91"])
def test_a_sync_matches_the_preset_by_either_notes_spelling(plugin, monkeypatch, line):
    # the id line beats the material/vendor ranking: "Odd Name" would never score as the PETG Basic preset
    plugin.orca_stub.bundle = Bundle([Preset("Generic PETG", "Generic", "PETG", user=True),
                                      Preset("Odd Name", "Other", "PETG", notes=line)], ["a"])
    monkeypatch.setattr(plugin, "http_json", fake_http(None, active=9))
    ok, text = plugin.run_sync()
    assert ok, text
    assert plugin.orca_stub.selected == [(1, "Odd Name")] and "filament id in preset notes" in text


def test_the_new_spelling_wins_over_an_old_line_and_a_list_ends_at_the_line_end(plugin):
    both = "Spoolman filament ids: 5\nInventory filament ids: 9"
    assert plugin.inventory_ids(both) == {9}
    assert plugin.inventory_ids("Inventory filament ids: 9\nSpoolman filament ids: 5") == {9}
    assert plugin.inventory_ids("Spoolman filament ids: 1, 13\n240 C") == {1, 13}
    assert plugin.inventory_ids("Inventory filament ids: 1\nInventory filament ids: 2") == {2}
