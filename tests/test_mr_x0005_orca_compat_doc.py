"""RTA-X0005: the user guide's Orca Slicer `compatible_printers` example must name printer presets Orca has.

Orca Slicer names a printer preset `<printer> <nozzle> nozzle` (for example `Sovol SV08 MAX 0.4 nozzle`), which is the
generator's default (`OrcaPrinter.compatible`). An example that maps a nozzle to another name makes Orca Slicer treat
every synced preset as incompatible and hide it.
"""
import json
import re
from pathlib import Path

GUIDE = Path(__file__).resolve().parents[1] / "docs" / "user-guide.md"  # the user guide the example lives in
SECTION = "## Slicer presets in Orca Slicer"  # heading of the section that documents `slicer_printers`


def _section() -> str:
    text = GUIDE.read_text(encoding="utf-8")
    start = text.index(SECTION)
    end = text.find("\n## ", start + len(SECTION))
    return text[start:end if end != -1 else len(text)]


def _entries(section: str) -> list[dict]:
    out = []
    for block in re.findall(r"```[a-z]*\n(.*?)```", section, flags=re.S):
        if not block.strip().startswith("[") or '"nozzles"' not in block:      # the list `config set slicer_printers` reads
            continue
        out += json.loads(block.strip())
    return out


def test_every_documented_compatible_printer_is_an_orca_printer_preset_name():
    entries = _entries(_section())
    assert entries, "the section must still show a slicer_printers example"
    for entry in entries:
        for nozzle, printer in (entry.get("compatible_printers") or {}).items():
            assert printer == f"{entry['name']} {nozzle} nozzle", (nozzle, printer)


def test_the_guide_names_orca_s_own_printer_preset_form():
    assert "Sovol SV08 MAX 0.4 nozzle" in _section()
