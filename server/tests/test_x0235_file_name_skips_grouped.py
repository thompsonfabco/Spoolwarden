"""RTA-X0235: a product name too long to be a file name on the PC skips every printer x nozzle preset of its line. The
build said so once per skipped preset, each problem repeating the whole name. It now says it once per line and slicer:
the line id, how many presets were skipped and the first of them shortened."""
from __future__ import annotations

import test_generate as TG
import test_generate_orca as TGO

LONG = "PLA+ " + "Extra Long Name " * 20  # a product name whose presets cannot be file names on the PC
SKIP = "cannot be a file name on the PC"  # the words of the skip problem


def _skips(manifest):
    return [p for p in manifest["problems"] if SKIP in p]


def test_one_problem_per_line_and_slicer(tmp_path):
    manifest, ls = TGO.build(tmp_path, [TG.fil(17, LONG)], presets_orca=True)
    skips = _skips(manifest)
    assert len(skips) == 2, skips                         # Bambu Studio and Orca Slicer, not one per preset
    (lid,) = list(ls)
    for p in skips:
        assert p.startswith(f"{lid}: ") and "skipped" in p
        assert p.count("Extra Long Name") < 5, p          # the name is shortened, not repeated whole
    assert any("Orca Slicer" in p for p in skips) and not all("Orca Slicer" in p for p in skips)


def test_the_count_is_the_number_skipped(tmp_path):
    manifest, _ls = TG.build(tmp_path, [TG.fil(17, LONG)])
    (p,) = _skips(manifest)
    assert manifest["presets"] == []
    n = int(p.split(": ", 1)[1].split(" ", 1)[0])
    assert n > 1 and f"{n} presets" in p
