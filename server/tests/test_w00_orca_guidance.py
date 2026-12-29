"""Orca preset guidance for a configured Klipper printer without a matching target."""
import json

import pytest
import test_builds as TB
from test_presets_updates import env  # noqa: F401

from spoolwarden import cli, config
from spoolwarden.bridge import registry
from spoolwarden.profiles import builds
from spoolwarden.setup_console import presets_tab


@pytest.fixture
def klipper(env):  # noqa: F811
    registry.remove("S1")
    registry.add_klipper("SV08 MAX", "private-printer.local")
    TB.synced(env)
    return env


def _run(sm, capsys, *args):
    rc = cli.main(["presets", *args], sm_factory=lambda: sm)
    got = capsys.readouterr()
    assert rc == 0, got.err
    return got.out


@pytest.mark.parametrize("command", ["build", "status"])
def test_zero_build_explains_how_to_request_orca(klipper, capsys, command):
    before = config.load()
    if command == "status":
        assert builds.run_build(klipper)["ok"]
    text = " ".join(_run(klipper, capsys, command).split())
    assert ("Presets built: 0." if command == "build" else "Presets: 0.") in text
    assert "Problems: 1" in text and "no Bambu Lab printer" in text
    for term in ("klipper", "slicer_printers", "exact orca printer name", "nozzle", "rebuild", "sync"):
        assert term in text.lower(), text
    assert config.load() == before


def test_public_view_and_json_preserve_zero_result(klipper, capsys):
    result = json.loads(_run(klipper, capsys, "build", "--json"))
    view = presets_tab._view()
    assert result == {"ok": True, "presets": 0, "problems": view["problems"]}
    assert view["presets"] == 0 and view["orca_presets"] is None
    assert view["build"]["problems"] == len(view["problems"]) == 1
    assert view.get("orca_guidance") is True
    public = json.dumps(view)
    for private in ("sv08 max", "sv08-max", "private-printer.local"):
        assert private not in public.lower()
    expected = json.loads(public)
    del expected["orca_guidance"]
    assert json.loads(_run(klipper, capsys, "status", "--json")) == expected


@pytest.mark.parametrize(("settings", "needed"), [
    ({"presets_orca": True}, True),
    ({"slicer_printers": [{"name": "Custom", "label": " SV08 MAX ", "nozzles": ["0.4"]}]}, False),
    ({"slicer_printers": [{"name": "Brand SV08 MAX", "nozzles": ["0.4"]}]}, True),
    ({"slicer_printers": [{"name": "Other", "nozzles": ["0.4"]}]}, True),
    ({"slicer_printers": [{"name": "SV08 MAX", "nozzles": ["0.4"]}]}, False),
    ({"slicer_printers": [{"name": "Other", "label": "SV08 MAX", "nozzles": ["0.4"]}]}, False),
])
def test_only_a_matching_request_clears_guidance(klipper, settings, needed):
    from spoolwarden.profiles import orca_guidance

    assert orca_guidance.needed({**config.load(), **settings}) is needed


def test_no_configured_klipper(env, capsys):  # noqa: F811
    TB.synced(env)
    assert "slicer_printers" not in _run(env, capsys, "build")
    assert builds.current()["presets"] > 0
    assert not presets_tab._view().get("orca_guidance")
    registry.upsert(registry.Printer(serial="found", name="SV08 MAX", family="klipper", configured=False))
    assert not presets_tab._view().get("orca_guidance")


@pytest.mark.parametrize(("nozzles", "problem", "needed"), [
    ([], "nozzles must be a list", True),
    (["0.4"], "no Orca Slicer system presets yet", False),
])
def test_existing_target_diagnostics_survive(klipper, capsys, nozzles, problem, needed):
    target = {"name": "SV08 MAX", "slicer": "orca", "nozzles": nozzles}
    config.save({**config.load(), "slicer_printers": [target]})
    text = " ".join(_run(klipper, capsys, "build").split())
    assert problem in text
    view = presets_tab._view()
    assert any(problem in p for p in view["problems"])
    assert view.get("orca_guidance", False) is needed
    if not needed:
        assert "slicer_printers" not in text


def test_unreadable_registry_omits_advice_without_losing_status(klipper, monkeypatch, capsys):
    def unreadable():
        raise registry.RegistryError("private printer details")

    monkeypatch.setattr(registry, "peek", unreadable)
    build = json.loads(_run(klipper, capsys, "build", "--json"))
    assert build["ok"] and build["presets"] == 0
    view = presets_tab._view()
    assert view["on"] and "orca_guidance" not in view
    assert "private printer details" not in json.dumps(view)
    assert json.loads(_run(klipper, capsys, "status", "--json")) == json.loads(json.dumps(view))


@pytest.mark.parametrize("entry", [
    {"name": "Sovol SV08 MAX 1.0"},
    {"name": "Custom", "compatible_printers": {"1.0": "Sovol SV08 MAX 1.0"}},
])
def test_saved_hardware_mapping_matches_orca_target(klipper, entry):
    from spoolwarden.bridge.klipper import detect
    from spoolwarden.bridge.klipper.manager import printer_dir
    from spoolwarden.profiles import orca_guidance

    printer, = registry.load().values()
    folder = printer_dir(printer.serial)
    folder.mkdir(parents=True, exist_ok=True)
    detect.save(detect.Detected("SOVOL-SV08-MAX", "single", True, "SV08MAX", []), folder / "detected.xml")
    target = {**entry, "slicer": "orca", "nozzles": ["1.0"]}
    assert not orca_guidance.needed({**config.load(), "slicer_printers": [target]})
    # Hardware sizes compare numerically, but the generator keys overrides by the requested string.
    target["nozzles"] = ["1"]
    assert orca_guidance.needed({"slicer_printers": [target]}) is ("compatible_printers" in entry)
    target["compatible_printers"] = {"1": "Sovol SV08 MAX 1.0"}
    assert not orca_guidance.needed({"slicer_printers": [target]})
